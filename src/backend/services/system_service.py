"""
System manifest parsing and deployment service.

Handles YAML parsing, validation, agent naming, and deployment orchestration.
"""
import asyncio
import json
import os
import stat
import time
import yaml

from utils.safe_yaml import (
    AliasPolicy,
    HardenedYamlError,
    load_hardened_yaml,
)
import re
import logging
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Set, Tuple, Optional

from fastapi import HTTPException, Request

from models import (
    AgentConfig,
    SystemManifest,
    SystemAgentConfig,
    SystemPermissions,
    SystemViewConfig,
    BundledManifestDetail,
    BundledManifestSummary,
    MANIFEST_MAX_BYTES,
    SystemApplyAdoption,
    SystemApplyBlocker,
    SystemApplyChange,
    SystemApplyDrift,
    SystemApplyFailure,
    SystemApplyMember,
    SystemApplyPromptVerdict,
    SystemApplyResponse,
    SystemApplyViewVerdict,
    SystemDeployFailure,
    SystemDeployResponse,
    SystemSchedulePreview,
    User,
)
from database import db
from db_models import ScheduleCreate, SystemViewCreate
from redis_breaker_util import LeaseState, SingleFlightLock, get_breaker_redis
from utils.credential_sanitizer import redact_url_userinfo, sanitize_text
from utils.log_masking import masked_traceback

logger = logging.getLogger(__name__)

# trinity-enterprise#125: cap on a single agent-create failure reason in the
# deploy report (the full text is still in the backend log).
_REASON_MAX_LEN = 500

# ent#126: every top-level manifest key `parse_manifest` reads. Kept next to the
# parser so adding a key to one without the other is visible in review.
_KNOWN_MANIFEST_KEYS = frozenset({
    "name", "description", "prompt", "agents", "permissions",
    "default_tags", "system_view",
    "naming",  # trinity-enterprise#1030
})

# trinity-enterprise#1030: keys read but left out of the unknown-key warning's
# "Recognized keys are:" list, because that text is create-mode output pinned
# byte-for-byte by `test_ent695_create_mode_golden.py` (AC6 of ent#695). The
# key is recognised all the same: it is never an unknown key.
_UNLISTED_MANIFEST_KEYS = frozenset({"naming"})

# trinity-enterprise#1030: the values `naming:` may take. `prefixed` is today.
MANIFEST_NAMING_MODES = ("prefixed", "bare")
# #4131: a manifest key accepts what the platform's own name producers write —
# the create route's `[a-z0-9_.-]` charset (`sanitize_agent_name`), including a
# chained `_N` suffix from `get_next_agent_name` (`writer_2`, `writer_2_2`). An
# exported suffixed member must parse again, in both naming modes.
MANIFEST_KEY_RE = re.compile(r"^[a-z0-9]([a-z0-9_.-]*[a-z0-9_.])?\Z")

# #2373: the per-agent equivalent. `parse_manifest` reads exactly these and
# dropped everything else silently.
_KNOWN_AGENT_KEYS = frozenset({
    "template", "resources", "folders", "schedules", "tags",
    "kind",  # trinity-enterprise#704
    "runtime", "runtime_model",  # trinity-enterprise#1383
    "skills", "skill_sets", "grants", "gates",  # trinity-enterprise#1030
    "seat", "person_seats",  # trinity-enterprise#1030 CP4
    "deploy",  # trinity-enterprise#1030 CP5
    "credentials",  # trinity-enterprise#1109: variable NAMES the member needs
    "run_limits",  # trinity-enterprise#1512: turns and time limit
})

# trinity-enterprise#1030: the per-agent twin of `_UNLISTED_MANIFEST_KEYS` —
# read, never unknown, but left out of the pinned "Recognised per-agent keys
# are:" text.
_UNLISTED_AGENT_KEYS = frozenset({"skills", "skill_sets", "grants", "gates",
                                  "seat", "person_seats", "deploy",
                                  "credentials",  # trinity-enterprise#1109
                                  "runtime", "runtime_model",  # trinity-enterprise#1383
                                  "run_limits"})  # trinity-enterprise#1512

# trinity-enterprise#1030 CP5 (T6 = A): nothing platform-side records a
# `deploy: false` member, so no export can carry one. Every export says so in
# its text, where a reconciler diffing it against its committed file sees it.
DECLARED_ONLY_EXPORT_HEADER = ("# unobserved: declared-only members (deploy: false) are not "
                               "stored platform-side and are not exported")

# trinity-enterprise#1030 CP5: what a `deploy: false` member may carry and
# nothing reads — `template` is the only key it is checked against (catalog),
# and `folders` / explicit `permissions` are refused outright.
_DECLARED_ONLY_IGNORED_KEYS = ("skills", "skill_sets", "grants", "gates", "seat",
                               "person_seats", "schedules", "tags", "resources", "kind",
                               "run_limits",  # trinity-enterprise#1512
                               "runtime", "runtime_model")  # trinity-enterprise#1383

# trinity-enterprise#1030 CP3: the fields one `gates:` entry may carry — the
# gate map's own write request (`SkillGateSetRequest`).
_GATE_ENTRY_KEYS = ("approver", "deadline_hours")


# --- Manifest YAML hardening (#1884, shared since ent#314) ----------------
#
# The guards themselves now live in `utils/safe_yaml.py`, which ent#314 made the
# single implementation for every author-controlled document (this manifest,
# `template.yaml`, skills frontmatter). Three near-copies had accumulated; the
# catalog path had none at all, which is what ent#314 fixes. Everything below is
# the manifest's POLICY — its budgets, its error type, its published codes — not
# a second copy of the mechanism.

# Bounds the INPUT. Deliberately not sufficient on its own: alias expansion is
# bounded by the budget below, because a few hundred bytes can expand to
# hundreds of MB while sitting comfortably under any size cap.
#
# Defined ONCE, in `models.py`, and imported above (ent#126 + #1884 + ent#314
# merge): the same number bounds this parse cap and the bundled-catalog file
# read below. A second local definition here would shadow the import silently
# and let the two drift apart — precisely the failure the shared constant
# exists to prevent.

# Bounds the EXPANSION COST, not the alias count — see utils/safe_yaml.py for
# why a `maxAliasCount` is the wrong shape for a bomb, and for the measurements.
MANIFEST_MAX_EXPANDED_NODES = 100_000


class ManifestError(HardenedYamlError):
    """A manifest the platform refuses to parse.

    A distinct type so the router can answer a NAMED 400 instead of letting a
    bomb surface as a request timeout or an unnamed 500 — which is the
    difference between "your manifest is malformed" and "Trinity is broken".

    ent#314: now a `HardenedYamlError` subclass, so the shared loader can raise
    exactly this type and every existing `except ManifestError` (and the
    router's code-to-400 mapping) keeps working unchanged.
    """


def _load_manifest_yaml(yaml_str: str):
    """Parse manifest YAML with the three guards applied.

    BUDGET rather than REJECT: a manifest may legitimately anchor a repeated
    agent block, and the measured budget already refuses the bomb (level 4 and
    up) while admitting the small honest anchor.
    """
    return load_hardened_yaml(
        yaml_str,
        kind="manifest",
        alias_policy=AliasPolicy.BUDGET,
        max_bytes=MANIFEST_MAX_BYTES,
        max_expanded_nodes=MANIFEST_MAX_EXPANDED_NODES,
        error_cls=ManifestError,
    )


def _parse_member_text(agent_name, key: str, value) -> Optional[str]:
    """A member key that is one short line of text, or absent."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"Agent '{agent_name}' {key} must be a non-empty text value")
    return value.strip()


def _parse_member_runtime(agent_name, value) -> Optional[str]:
    """trinity-enterprise#1383: `runtime: opencode`. Refused by name here, so a
    typo fails the manifest and not the third member of a half-built system."""
    from services import runtime_catalog

    text = _parse_member_text(agent_name, "runtime", value)
    if text is None:
        return None
    runtime = runtime_catalog.canonical(text)
    if runtime is None:
        raise ValueError(
            f"Agent '{agent_name}' runtime {text!r} is not a runtime this instance knows. "
            f"Supported runtimes: {', '.join(runtime_catalog.RUNTIME_IDS)}.")
    return runtime


def _parse_gates(agent_name, value) -> Optional[Dict[str, Dict[str, Any]]]:
    """trinity-enterprise#1030 CP3: `gates: {<skill>: {approver, deadline_hours}}`.
    A skill with no fields (`{}` or null) asks for the gate map's defaults.
    The shape is refused by name; the VALUES are the gate map's to judge
    (`validate_gate_changes`, at plan time), so one validator answers."""
    if value is None:
        return None
    shape = (f"Agent '{agent_name}' gates must be a map of skill name to "
             f"{{approver, deadline_hours}}")
    if not isinstance(value, dict):
        raise ValueError(shape)
    out: Dict[str, Dict[str, Any]] = {}
    for skill, spec in value.items():
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            raise ValueError(shape)
        extra = sorted(str(k) for k in spec if k not in _GATE_ENTRY_KEYS)
        if extra:
            raise ValueError(
                f"Agent '{agent_name}' gate '{skill}': unknown key(s): {', '.join(extra)}. "
                f"Recognised gate keys are: {', '.join(_GATE_ENTRY_KEYS)}.")
        out[str(skill)] = {k: spec[k] for k in _GATE_ENTRY_KEYS if k in spec}
    return out


def parse_manifest(yaml_str: str) -> SystemManifest:
    """
    Parse YAML string into SystemManifest.

    Raises:
        ManifestError: If the manifest is oversized, uses more aliases than the
            expansion budget allows, or carries a duplicate key (#1884). A
            subclass of ValueError, so existing callers catching ValueError are
            unaffected.
        ValueError: If required fields are missing.
    """
    data = _load_manifest_yaml(yaml_str)

    if not data:
        raise ValueError("Empty manifest")

    if not isinstance(data, dict):
        raise ValueError("Manifest must be a YAML object")

    # Validate required fields
    if "name" not in data:
        raise ValueError("Missing required field: name")
    if not isinstance(data["name"], str):
        raise ValueError("Field 'name' must be a string")
    if data.get("description") is not None and not isinstance(data["description"], str):
        raise ValueError("Field 'description' must be a string")
    if data.get("prompt") is not None and not isinstance(data["prompt"], str):
        raise ValueError("Field 'prompt' must be a string")
    if "agents" not in data or data["agents"] is None:
        raise ValueError("Missing required field: agents (must have at least 1)")
    if not isinstance(data["agents"], dict):
        raise ValueError("Field 'agents' must be a YAML object mapping agent names to configs")
    if not data["agents"]:
        raise ValueError("Missing required field: agents (must have at least 1)")

    # Parse agents
    agents = {}
    # #2373: per-agent unknown keys, collected the way top-level ones already are
    # (ent#126). Five keys are read and everything else was dropped in SILENCE —
    # `credentials:`, `skills:`, `display_label:` all vanished without a word,
    # and those are precisely the fields people try first. A manifest that half
    # works while saying nothing is worse than one that is refused.
    unknown_agent_keys = {}
    from services.system_apply import seats as apply_seats  # trinity-enterprise#1030 CP4
    for agent_name, agent_config in data["agents"].items():
        if not isinstance(agent_name, str):
            raise ValueError(f"Agent key {agent_name!r} in 'agents' must be a string")
        if not isinstance(agent_config, dict):
            raise ValueError(f"Agent '{agent_name}' config must be an object")
        if "template" not in agent_config:
            raise ValueError(f"Agent '{agent_name}' missing required field: template")
        if not isinstance(agent_config["template"], str):
            raise ValueError(f"Agent '{agent_name}' field 'template' must be a string")
        if agent_config.get("resources") is not None and not isinstance(agent_config["resources"], dict):
            raise ValueError(f"Agent '{agent_name}' field 'resources' must be a YAML object")
        if agent_config.get("folders") is not None and not isinstance(agent_config["folders"], dict):
            raise ValueError(f"Agent '{agent_name}' field 'folders' must be a YAML object")
        if agent_config.get("schedules") is not None and not (
            isinstance(agent_config["schedules"], list)
            and all(isinstance(s, dict) for s in agent_config["schedules"])
        ):
            raise ValueError(f"Agent '{agent_name}' field 'schedules' must be a list of objects")
        if agent_config.get("tags") is not None and not (
            isinstance(agent_config["tags"], list)
            and all(isinstance(t, str) for t in agent_config["tags"])
        ):
            raise ValueError(f"Agent '{agent_name}' field 'tags' must be a list of strings")

        extra = sorted(str(k) for k in set(agent_config.keys()) - _KNOWN_AGENT_KEYS)
        # trinity-enterprise#1109: `credentials:` is read ONLY as a list of
        # variable names. The older map form (`credentials: {KEY: value}`,
        # which this parser never read) stays what it was — an unknown key,
        # warned about and dropped — so a manifest that deployed yesterday
        # deploys byte-identically today and no value is ever read from one.
        if "credentials" in agent_config and not isinstance(agent_config["credentials"], list):
            extra = sorted(extra + ["credentials"])
        if extra:
            unknown_agent_keys[str(agent_name)] = extra

        for list_key in ("skills", "skill_sets", "grants"):  # trinity-enterprise#1030
            value = agent_config.get(list_key)
            if value is not None and not (
                    isinstance(value, list) and all(isinstance(v, str) for v in value)):
                raise ValueError(f"Agent '{agent_name}' {list_key} must be a list of names")
        if "deploy" in agent_config and not isinstance(agent_config["deploy"], bool):
            raise ValueError(f"Agent '{agent_name}' deploy must be true or false")
        credentials = agent_config.get("credentials")
        if not isinstance(credentials, list):
            credentials = None  # the legacy map form: unknown, warned, dropped (above)
        if credentials is not None:
            # trinity-enterprise#1109: names only, each one a variable the
            # platform can set in an agent (so a value pasted here is refused
            # by shape, and a name the platform writes by policy). The list is
            # read, never written from: a name the owner sets rather than a
            # credential ask is listed like any other.
            from services import credential_ask_policy
            for position, entry in enumerate(credentials, start=1):
                problem = credential_ask_policy.credential_name_problem(entry)
                if problem is not None:
                    # Named by POSITION, never echoed: a value pasted where a
                    # name belongs would otherwise come back in the error.
                    words = credential_ask_policy.fill_refusal_message(problem)
                    raise ValueError(
                        f"Agent '{agent_name}' credentials: entry {position} is not a variable "
                        f"name the platform can set ({problem}): {words[0].lower()}{words[1:]}")

        # trinity-enterprise#1512: refused by name (field and bounds), the
        # same bounds the guardrails route enforces.
        from utils import run_limits as _run_limits
        member_run_limits = _run_limits.parse(
            agent_config.get("run_limits"), f"Agent '{agent_name}'")

        agents[agent_name] = SystemAgentConfig(
            template=agent_config["template"],
            resources=agent_config.get("resources"),
            folders=agent_config.get("folders"),
            schedules=agent_config.get("schedules"),
            tags=agent_config.get("tags"),  # ORG-001 Phase 4
            kind=agent_config.get("kind"),  # trinity-enterprise#704
            runtime=_parse_member_runtime(agent_name, agent_config.get("runtime")),  # ent#1383
            runtime_model=_parse_member_text(agent_name, "runtime_model", agent_config.get("runtime_model")),
            skills=agent_config.get("skills"),  # trinity-enterprise#1030
            skill_sets=agent_config.get("skill_sets"),
            grants=agent_config.get("grants"),  # trinity-enterprise#1030 CP2
            gates=_parse_gates(agent_name, agent_config.get("gates")),  # CP3
            # CP4: the shapes are refused by name; a person seat never names a person.
            seat=apply_seats.parse_seat(agent_name, agent_config.get("seat")),
            person_seats=apply_seats.parse_person_seats(
                agent_name, agent_config.get("person_seats")),
            deploy=agent_config.get("deploy", True),  # trinity-enterprise#1030 CP5
            credentials=credentials,  # trinity-enterprise#1109
            run_limits=member_run_limits,  # trinity-enterprise#1512
        )

    # Parse permissions
    permissions = None
    if "permissions" in data and data["permissions"] is not None:
        perm_data = data["permissions"]
        if not isinstance(perm_data, dict):
            raise ValueError(
                "Field 'permissions' must be a YAML object with 'preset' or 'explicit'"
            )
        preset = perm_data.get("preset")
        if preset is not None and not isinstance(preset, str):
            raise ValueError("Field 'permissions.preset' must be a string")
        explicit = perm_data.get("explicit")
        if explicit is not None and not (
            isinstance(explicit, dict)
            and all(
                isinstance(src, str)
                and isinstance(targets, list)
                and all(isinstance(t, str) for t in targets)
                for src, targets in explicit.items()
            )
        ):
            raise ValueError(
                "Field 'permissions.explicit' must be a YAML object mapping agent names "
                "to lists of target agent names"
            )
        permissions = SystemPermissions(
            preset=preset,
            explicit=explicit,
        )

    # ORG-001 Phase 4: Parse default_tags
    default_tags = data.get("default_tags")
    if default_tags is not None and not (
        isinstance(default_tags, list) and all(isinstance(t, str) for t in default_tags)
    ):
        raise ValueError("Field 'default_tags' must be a list of strings")

    # ORG-001 Phase 4: Parse system_view
    system_view = None
    if "system_view" in data and data["system_view"] is not None:
        sv_data = data["system_view"]
        if not isinstance(sv_data, dict):
            raise ValueError("Field 'system_view' must be a YAML object with 'name'")
        if "name" not in sv_data or sv_data["name"] is None:
            raise ValueError("system_view.name is required")
        if not isinstance(sv_data["name"], str):
            raise ValueError("Field 'system_view.name' must be a string")
        if sv_data.get("icon") is not None and not isinstance(sv_data["icon"], str):
            raise ValueError("Field 'system_view.icon' must be a string")
        if sv_data.get("color") is not None and not isinstance(sv_data["color"], str):
            raise ValueError("Field 'system_view.color' must be a string")
        if "shared" in sv_data and not isinstance(sv_data["shared"], bool):
            raise ValueError("Field 'system_view.shared' must be true or false")
        system_view = SystemViewConfig(
            name=sv_data["name"],
            icon=sv_data.get("icon"),
            color=sv_data.get("color"),
            shared=sv_data.get("shared", True),
        )

    # trinity-enterprise#1030: absent is `prefixed` (today). Any present value
    # is carried as text so `validate_manifest` names the refusal — YAML reads
    # `naming: yes` as a boolean and `naming: 1` as an int.
    naming = data["naming"] if "naming" in data else "prefixed"

    return SystemManifest(
        name=data["name"],
        naming=naming if isinstance(naming, str) else str(naming),
        description=data.get("description"),
        prompt=data.get("prompt"),
        agents=agents,
        permissions=permissions,
        default_tags=default_tags,
        system_view=system_view,
        # ent#126: everything above is every key this parser reads. Anything else
        # is silently dropped, which is how `trinity_prompt:` (a typo for
        # `prompt:`) and `auto_start:` sat in a shipped manifest doing nothing.
        # Recorded, not rejected — `validate_manifest` turns these into warnings,
        # because rejecting would 400 manifests that deploy successfully today.
        # `str(k)` because YAML keys are not necessarily strings: YAML 1.1
        # renders bare `on`/`off`/`yes`/`no` as BOOLEANS and `2:` as an int, so
        # a mixed-type set makes `sorted` raise TypeError -> a raw 500 from a
        # manifest that deployed fine before this key check existed, and a
        # single non-string key fails the List[str] field with a raw Pydantic
        # dump. Both are exactly the unnamed-500 this warning exists to prevent.
        unknown_keys=sorted(str(k) for k in set(data.keys()) - _KNOWN_MANIFEST_KEYS),
        unknown_agent_keys=unknown_agent_keys,
    )


def validate_manifest(manifest: SystemManifest) -> List[str]:
    """
    Validate manifest and return warnings.

    Returns:
        List of warning messages (empty if all valid)

    Raises:
        ValueError: If validation fails
    """
    warnings = []

    # Validate system name
    if not re.match(r'^[a-z0-9][a-z0-9-]{0,48}[a-z0-9]\Z|^[a-z0-9]{1,2}\Z', manifest.name):
        raise ValueError(
            f"Invalid system name '{manifest.name}': must be 1-50 chars, "
            "lowercase alphanumeric and hyphens, start/end with alphanumeric"
        )

    # trinity-enterprise#1030: under `bare` a key is the agent's full name. The
    # agent-name rule below already holds for both modes, and a key equal to
    # the system name is allowed (an agent may be named like its system).
    if manifest.naming not in MANIFEST_NAMING_MODES:
        raise ValueError(
            f"Invalid naming '{manifest.naming}': naming must be 'prefixed' or 'bare'"
        )

    # Validate agent names
    for agent_name in manifest.agents.keys():
        if not MANIFEST_KEY_RE.match(agent_name):
            raise ValueError(
                f"Invalid agent name '{agent_name}': must be lowercase alphanumeric, "
                "hyphens, underscores or dots, starting with a letter or digit and "
                "not ending with a hyphen"
            )

    # Validate template references
    for agent_name, config in manifest.agents.items():
        template = config.template
        if not (template.startswith("github:") or template.startswith("local:")):
            raise ValueError(
                f"Agent '{agent_name}': template must start with 'github:' or 'local:'"
            )

    # Validate permissions
    if manifest.permissions:
        if manifest.permissions.preset and manifest.permissions.explicit:
            raise ValueError("Cannot specify both preset and explicit permissions")

        if manifest.permissions.preset:
            valid_presets = ["full-mesh", "orchestrator-workers", "none"]
            if manifest.permissions.preset not in valid_presets:
                raise ValueError(
                    f"Invalid permission preset '{manifest.permissions.preset}': "
                    f"must be one of {valid_presets}"
                )

            # #4895: orchestrator-workers grants nothing without a member keyed
            # 'orchestrator', so refuse the manifest instead of warning beside 'valid'.
            if manifest.permissions.preset == "orchestrator-workers":
                if "orchestrator" not in manifest.agents:
                    raise ValueError(
                        "Permission preset 'orchestrator-workers' requires an agent "
                        "keyed 'orchestrator' in 'agents'"
                    )

        if manifest.permissions.explicit:
            agent_names = set(manifest.agents.keys())
            for source, targets in manifest.permissions.explicit.items():
                if source not in agent_names:
                    raise ValueError(f"Unknown agent in permissions: {source}")
                for target in targets:
                    if target not in agent_names:
                        raise ValueError(f"Unknown agent in permissions: {target}")
            # trinity-enterprise#1030 CP5: a member that is not deployed has
            # no edges to declare.
            for source, targets in manifest.permissions.explicit.items():
                for short in [source, *targets]:
                    if not manifest.agents[short].deploy:
                        raise ValueError(
                            f"Permissions name declared-only member '{short}' (deploy: false): "
                            f"a member that is not deployed can neither call nor be called")

        # trinity-enterprise#1030 CP5: a preset is derived, so it resolves over
        # the deployed members only and says so; never a refusal.
        declared_only = sorted(s for s, c in manifest.agents.items() if not c.deploy)
        if manifest.permissions.preset in ("full-mesh", "orchestrator-workers") and declared_only:
            warnings.append(
                f"Permission preset '{manifest.permissions.preset}' resolves over deployed "
                f"members only; declared-only members (deploy: false) get no edges: "
                f"{', '.join(declared_only)}.")

    # trinity-enterprise#1030 CP5: a declared-only member mounts nothing.
    for agent_name, config in manifest.agents.items():
        if not config.deploy and config.folders is not None:
            raise ValueError(
                f"Agent '{agent_name}' is declared-only (deploy: false) and cannot declare "
                f"folders: a member that is not deployed shares and mounts nothing")
        # Everything else it declares is parsed and never applied or
        # reported; say so once, naming every such key.
        if not config.deploy:
            ignored = [key for key in _DECLARED_ONLY_IGNORED_KEYS
                       if getattr(config, key) is not None]
            if ignored:
                warnings.append(
                    f"Agent '{agent_name}' is declared-only (deploy: false); ignored key(s): "
                    f"{', '.join(ignored)}. A member that is not deployed is named, never "
                    f"configured: nothing it declares is written or reported.")

    # Validate schedules (if any)
    for agent_name, config in manifest.agents.items():
        if config.schedules:
            for i, schedule in enumerate(config.schedules):
                if "name" not in schedule:
                    raise ValueError(f"Agent '{agent_name}' schedule {i}: missing 'name'")
                if "cron" not in schedule:
                    raise ValueError(f"Agent '{agent_name}' schedule {i}: missing 'cron'")
                if "message" not in schedule:
                    raise ValueError(f"Agent '{agent_name}' schedule {i}: missing 'message'")

    # ORG-001 Phase 4: Validate tags
    tag_pattern = re.compile(r'^[a-z0-9][a-z0-9-]*[a-z0-9]$|^[a-z0-9]$')

    # trinity-enterprise#305: org-overlay namespaces are human-only, and this
    # writer bypasses the tags router's `_guard_org_namespace` (it calls
    # `db.set_agent_tags` directly). `deploy_system` is `require_role("creator")`,
    # which an agent-scoped key satisfies via its owner's role — so without
    # this check a prompt-injected agent could deploy a manifest that hangs a
    # fabricated node under a real manager. Rejected at validation, mirroring
    # the router guard.
    from db.tags import ORG_TAG_PREFIXES

    def _reject_org_tag(tag: str, where: str) -> None:
        normalized = tag.lower().strip()
        if normalized.startswith(ORG_TAG_PREFIXES):
            raise ValueError(
                f"{where} uses reserved org-overlay tag '{tag}': 'dept-*' and "
                "'reports-to-*' carry the org chart and can only be set by a "
                "human operator through the tags API"
            )

    # The system name is a tag writer too: `configure_tags` applies it to every
    # agent the manifest creates, so it meets the same reserved-prefix rule as
    # the manifest's own tags (trinity-enterprise#719).
    _reject_org_tag(manifest.name, "System name")

    # Validate default_tags
    if manifest.default_tags:
        for tag in manifest.default_tags:
            if not tag_pattern.match(tag.lower().strip()):
                raise ValueError(
                    f"Invalid tag '{tag}': must be lowercase alphanumeric and hyphens"
                )
            _reject_org_tag(tag, "default_tags")

    # Validate per-agent tags
    for agent_name, config in manifest.agents.items():
        if config.tags:
            for tag in config.tags:
                if not tag_pattern.match(tag.lower().strip()):
                    raise ValueError(
                        f"Agent '{agent_name}' has invalid tag '{tag}': "
                        "must be lowercase alphanumeric and hyphens"
                    )
                _reject_org_tag(tag, f"Agent '{agent_name}'")

    # Validate system_view name
    if manifest.system_view:
        if not manifest.system_view.name or not manifest.system_view.name.strip():
            raise ValueError("system_view.name is required")

    # ent#126: surface silently-dropped top-level keys. A warning, not an error:
    # rejecting would break manifests that deploy today. The common case is a
    # near-miss key name (`trinity_prompt` for `prompt`) whose intent is lost
    # with no signal anywhere.
    if manifest.unknown_agent_keys:
        for _agent, _keys in sorted(manifest.unknown_agent_keys.items()):
            warnings.append(
                f"Agent '{_agent}': ignored unknown key(s): {', '.join(_keys)}. "
                f"Recognised per-agent keys are: "
                f"{', '.join(sorted(_KNOWN_AGENT_KEYS - _UNLISTED_AGENT_KEYS))}."
            )

    if manifest.unknown_keys:
        warnings.append(
            "Ignored unknown top-level key(s): "
            f"{', '.join(manifest.unknown_keys)}. "
            "Recognized keys are: "
            f"{', '.join(sorted(_KNOWN_MANIFEST_KEYS - _UNLISTED_MANIFEST_KEYS))}."
        )

    return warnings


def agent_exists(name: str) -> bool:
    """Check if an agent with this name already exists."""
    # Check database for ownership record
    owner = db.get_agent_owner(name)
    return owner is not None


async def _preview_member_names(
    agent_names: Dict[str, str],
    manifest: SystemManifest,
    current_user: User,
    preview_failed: list,
) -> List[str]:
    """#4889: each member name as the real create will see it. A refused name
    is appended to `preview_failed` with create's own sentence; a deleted
    agent's name the caller will take back is returned as a warning."""
    from services.agent_service import crud, name_claims

    warnings: List[str] = []
    for short_name, final_name in agent_names.items():
        try:
            claim = await name_claims.probe_reuse(await asyncio.to_thread(
                name_claims.classify_name, final_name, current_user))
        except Exception as e:  # noqa: BLE001 — unknown is never "free"
            logger.warning("[#4889] name check for %s failed: %s", final_name, e)
            preview_failed.append(SystemDeployFailure(
                name=final_name, short_name=short_name,
                template=manifest.agents[short_name].template or "",
                reason=("Could not check whether the name is free "
                        f"({type(e).__name__} — details in backend logs). Retry."),
                status_code=503))
            continue
        if claim.refused:
            preview_failed.append(SystemDeployFailure(
                name=final_name, short_name=short_name,
                template=manifest.agents[short_name].template or "",
                reason=claim.message, status_code=409))
        elif claim.reusable:
            warnings.append(f"{final_name}: {claim.message}")
        else:
            # #4918: create refuses a leftover volume through this function
            # (#1667, #4889), as apply's snapshot already asks. A reused
            # deleted name is not probed: its volumes move to the archive
            # name before create looks.
            try:
                refusal = await crud.create_volume_refusal(final_name)
            except Exception as e:  # noqa: BLE001 — unknown is never "free"
                logger.warning("[#4918] volume check for %s failed: %s", final_name, e)
                preview_failed.append(SystemDeployFailure(
                    name=final_name, short_name=short_name,
                    template=manifest.agents[short_name].template or "",
                    reason=("Could not check whether the name has a leftover data volume "
                            f"({type(e).__name__} — details in backend logs). Retry."),
                    status_code=503))
                continue
            if refusal is not None:
                preview_failed.append(SystemDeployFailure(
                    name=final_name, short_name=short_name,
                    template=manifest.agents[short_name].template or "",
                    reason=refusal.detail, status_code=409))
    return warnings


def get_next_agent_name(base_name: str) -> str:
    """
    Find next available name with _N suffix if base name exists.

    Examples:
        "my-agent" -> "my-agent" (if doesn't exist)
        "my-agent" -> "my-agent_2" (if my-agent exists)
        "my-agent" -> "my-agent_3" (if my-agent and my-agent_2 exist)
    """
    if not agent_exists(base_name):
        return base_name

    n = 2
    while agent_exists(f"{base_name}_{n}"):
        n += 1
    return f"{base_name}_{n}"


def _member_name(system_name: str, short: str, naming: str = "prefixed") -> str:
    """THE one rule for a member's agent name (trinity-enterprise#1030).

    `prefixed` (today): `<system>-<short>`. `bare`: the manifest key IS the
    name. Every site that names a member calls this — three f-string copies of
    one rule is how #2373 became a bug in three places.
    """
    return short if naming == "bare" else f"{system_name}-{short}"


def member_name(manifest: SystemManifest, short: str) -> str:
    """The agent name of manifest key `short`, under the manifest's `naming`."""
    return _member_name(manifest.name, short, manifest.naming)


def declared_names(manifest: SystemManifest) -> Dict[str, str]:
    """{short: agent name} for every declared member, in manifest order."""
    return {short: member_name(manifest, short) for short in manifest.agents}


def resolve_agent_names(
    system_name: str,
    agents: Dict[str, SystemAgentConfig],
    naming: str = "prefixed",
) -> Tuple[Dict[str, str], List[str]]:
    """
    Resolve short agent names to final names, handling conflicts.

    Args:
        system_name: The system name prefix
        agents: Dict of short_name -> agent config
        naming: `prefixed` (today) or `bare` (trinity-enterprise#1030); a
            taken name is `_N`-suffixed under both, as create mode always has

    Returns:
        Tuple of (name_mapping, warnings)
        - name_mapping: {short_name: final_name}
        - warnings: List of conflict warnings
    """
    name_mapping = {}
    warnings = []

    for short_name in agents.keys():
        base_name = _member_name(system_name, short_name, naming)
        final_name = get_next_agent_name(base_name)
        name_mapping[short_name] = final_name

        if final_name != base_name:
            warnings.append(
                f"Agent '{base_name}' already exists, will create '{final_name}'"
            )

    return name_mapping, warnings


# ============================================================================
# Phase 2: Configuration Functions
# ============================================================================

def resolve_permission_edges(
    agent_names: Dict[str, str],  # {short_name: final_name}
    permissions: Optional[SystemPermissions],
) -> Tuple[List[Tuple[str, List[str]]], int]:
    """Compute the permission write-set WITHOUT touching the database (ent#126).

    Returns ``(write_set, permissions_count)`` where ``write_set`` is the exact
    ordered sequence of ``db.set_agent_permissions(source, targets)`` calls the
    deploy would make, and ``permissions_count`` is the integer it would report.

    This exists so the dry-run preview and the real deploy compute topology from
    ONE piece of code: only the backend knows the resolved ``_N``-suffixed names,
    and a preview that re-derived the preset rules separately would drift from
    the writer the first time either changed. ``configure_permissions`` below is
    now a thin loop over this.

    An ordered list of pairs, not a dict, so the write SEQUENCE is faithful by
    construction — clearing an agent and then granting to it is observable
    ordering that a dict would silently normalise away.

    Every truthiness guard here is load-bearing and is pinned by
    ``tests/unit/test_ent126_permission_characterization.py``:

    * ``full-mesh``: ``if targets`` — a source with no targets is skipped
      entirely, never written as an empty list.
    * ``orchestrator-workers``: ``if workers`` guards the WHOLE body, so a lone
      orchestrator with zero workers writes nothing and counts 0; the count is
      ``len(workers)`` by assignment, and the worker-clearing writes are not
      counted.
    * ``none``: clears every agent but counts 0 — clearing is not "configuring".
    * ``explicit``: ``{}`` is falsy, so the branch is skipped and NOTHING is
      cleared (that is the ``none`` preset's job). Phase 1 clears every agent
      absent from ``explicit`` as a SOURCE — so a target-only agent is cleared
      first and granted-to second. Unknown targets are silently filtered;
      an unknown source is skipped.

    The unknown-source/target branches are unreachable from a manifest
    (``validate_manifest`` rejects them) but ARE reachable on the partial-deploy
    path, where the caller passes ``created_map`` — a subset of the resolved
    names. The preview is called with the FULL map, so it shows the optimistic
    topology; the UI says so.
    """
    if not permissions:
        return [], 0

    final_names = list(agent_names.values())
    write_set: List[Tuple[str, List[str]]] = []
    permissions_count = 0

    if permissions.preset == "full-mesh":
        # Every agent can communicate with every other agent
        for source in final_names:
            targets = [t for t in final_names if t != source]
            if targets:
                write_set.append((source, targets))
                permissions_count += len(targets)

    elif permissions.preset == "orchestrator-workers":
        # Only orchestrator can call workers
        # Workers cannot call anyone (clear their default permissions)
        orchestrator_short = "orchestrator"
        if orchestrator_short in agent_names:
            orchestrator = agent_names[orchestrator_short]
            workers = [n for n in final_names if n != orchestrator]
            if workers:
                # Set orchestrator permissions to call all workers
                write_set.append((orchestrator, workers))
                permissions_count = len(workers)

                # Clear worker permissions (set to empty list = clear all)
                for worker in workers:
                    write_set.append((worker, []))

    elif permissions.preset == "none":
        # No permissions - clear all default permissions for all system agents
        for agent in final_names:
            write_set.append((agent, []))

    elif permissions.explicit:
        # Apply explicit permission matrix
        # First, clear permissions for all system agents not in explicit config
        for short_name, final_name in agent_names.items():
            if short_name not in permissions.explicit:
                write_set.append((final_name, []))

        # Then set explicit permissions
        for source_short, target_shorts in permissions.explicit.items():
            source = agent_names.get(source_short)
            if not source:
                logger.warning(f"Unknown source agent in permissions: {source_short}")
                continue
            targets = [agent_names[t] for t in target_shorts if t in agent_names]
            # set_agent_permissions does a full replacement
            write_set.append((source, targets))
            permissions_count += len(targets)

    return write_set, permissions_count


def resolve_schedule_previews(
    agent_names: Dict[str, str],  # {short_name: final_name}
    agents_config: Dict[str, SystemAgentConfig],
) -> List[SystemSchedulePreview]:
    """Compute the schedules a deploy would create, WITHOUT writing them (ent#126).

    The schedule sibling of `resolve_permission_edges`, and `create_schedules`
    is now a thin loop over it. Mirrors that writer's iteration and its `.get()`
    defaults exactly — `enabled` defaulting to **True** is why a manifest that
    merely lists a schedule begins autonomous executions the moment it deploys,
    which is the thing the preview has to surface.

    Each preview is built through the same `ScheduleCreate` the writer constructs
    and checked with `validate_cron_expression` (#4895 — the same parser
    `create_agent_schedule` and the dedicated scheduler use), so any schedule
    whose field types, cron expression, or timezone would be refused surfaces
    HERE, in the preview, instead of passing dry run as `valid` or silently
    orphaning a schedule after deploy.

    **Nor does it model ent#89's duplicate-name skip.** `create_agent_internal`
    now materializes the TEMPLATE's own declared `schedules:`, and the writer
    skips any manifest schedule whose name already exists on the agent. This
    resolver is pure over the manifest and never reads a template, so a manifest
    schedule colliding with a template-declared one is still previewed here as
    "will be created" and is then skipped at deploy. The dry run names the
    collision instead in `warnings[]` (`_template_schedule_collision_warnings`,
    trinity-enterprise#984, `local:` templates only): the template's row is
    kept, with the template's `enabled`, which is NOT necessarily what this
    entry shows. These entries stay as they are so a preview without a
    collision is byte-identical.

    Pinned by `tests/unit/test_ent126_schedule_characterization.py`,
    `tests/unit/test_ent126_dry_run_preview.py`, and
    `tests/unit/test_4895_deploy_dry_run_validation.py`.
    """
    from services.schedule_validation import (
        ScheduleValidationError,
        validate_cron_expression,
    )

    previews: List[SystemSchedulePreview] = []

    for short_name, config in agents_config.items():
        final_name = agent_names.get(short_name)
        if not final_name or not config.schedules:
            continue

        for schedule_data in config.schedules:
            # The writer's own model and the scheduler's own cron/timezone
            # parser (#4895), so any schedule `create_agent_schedule` would
            # refuse is a PREVIEW blocker rather than passing dry run as valid.
            schedule_create = _build_schedule_create(schedule_data)
            try:
                validate_cron_expression(
                    schedule_create.cron_expression,
                    schedule_create.timezone or "UTC",
                )
            except ScheduleValidationError as e:
                raise ScheduleValidationError(
                    f"Agent '{short_name}' schedule '{schedule_create.name}': {e}"
                ) from e
            previews.append(SystemSchedulePreview(
                agent=final_name,
                short_name=short_name,
                name=schedule_create.name,
                cron=schedule_create.cron_expression,
                message=schedule_create.message,
                enabled=schedule_create.enabled,
                timezone=schedule_create.timezone,
                description=schedule_create.description,
            ))

    return previews


def _build_schedule_create(schedule_data: dict) -> ScheduleCreate:
    """Map one manifest schedule entry onto `ScheduleCreate` (ent#126).

    The single mapping shared by the preview resolver and the writer, so the
    manifest key names (`cron` -> `cron_expression`) and the three `.get()`
    defaults cannot diverge between what a preview shows and what deploy writes.
    Fields the manifest never populates (timeout_seconds, allowed_tools,
    retries) keep their model defaults. `model` (MODEL-001) is carried: #4151
    found it silently dropped, so a scheduled run used the agent default while
    the dry run and the result reported a clean create.
    """
    return ScheduleCreate(
        name=schedule_data["name"],
        cron_expression=schedule_data["cron"],
        message=schedule_data["message"],
        enabled=schedule_data.get("enabled", True),
        timezone=schedule_data.get("timezone", "UTC"),
        description=schedule_data.get("description"),
        model=schedule_data.get("model"),
    )


async def configure_permissions(
    agent_names: Dict[str, str],  # {short_name: final_name}
    permissions: Optional[SystemPermissions],
    created_by: str
) -> int:
    """
    Apply permission configuration based on preset or explicit rules.

    Thin writer over `resolve_permission_edges` (ent#126): the topology decision
    lives in the pure resolver the dry-run preview also uses, and this function
    only performs the writes and the logging. Behaviour is unchanged and pinned
    by `tests/unit/test_ent126_permission_characterization.py`.

    Args:
        agent_names: Mapping of short names to final agent names
        permissions: Permission configuration from manifest
        created_by: Username for audit trail

    Returns:
        Number of permissions configured
    """
    write_set, permissions_count = resolve_permission_edges(agent_names, permissions)

    for source, targets in write_set:
        db.set_agent_permissions(source, targets, created_by)
        if targets:
            logger.info(f"Granted {source} permissions to call: {targets}")
        else:
            logger.info(f"Cleared permissions for {source}")

    if permissions:
        mode = permissions.preset or ("explicit" if permissions.explicit else "none-specified")
        logger.info(
            f"Permission mode '{mode}': {len(write_set)} write(s), "
            f"{permissions_count} permission(s) granted"
        )

    return permissions_count


def configure_folders(
    agent_names: Dict[str, str],  # {short_name: final_name}
    agents_config: Dict[str, SystemAgentConfig]
) -> int:
    """
    Configure shared folder settings for all agents.

    Args:
        agent_names: Mapping of short names to final agent names
        agents_config: Agent configurations from manifest

    Returns:
        Number of folder configs created
    """
    folders_configured = 0

    for short_name, config in agents_config.items():
        final_name = agent_names.get(short_name)
        if not final_name:
            continue

        if config.folders:
            expose = config.folders.get("expose", False)
            consume = config.folders.get("consume", False)

            db.upsert_shared_folder_config(
                agent_name=final_name,
                expose_enabled=expose,
                consume_enabled=consume
            )
            folders_configured += 1
            logger.info(f"Configured folders for {final_name}: expose={expose}, consume={consume}")

    return folders_configured


def create_schedules(
    agent_names: Dict[str, str],  # {short_name: final_name}
    agents_config: Dict[str, SystemAgentConfig],
    owner_username: str
) -> int:
    """
    Create schedules for all agents.

    Args:
        agent_names: Mapping of short names to final agent names
        agents_config: Agent configurations from manifest
        owner_username: Username for schedule ownership

    Returns:
        Number of schedules created
    """
    schedules_count = 0

    for short_name, config in agents_config.items():
        final_name = agent_names.get(short_name)
        if not final_name or not config.schedules:
            continue

        # trinity-enterprise#89: this runs AFTER `create_agent_internal`, which
        # now materializes the TEMPLATE's declared `schedules:`. Without a
        # name-match skip, a manifest declaring `daily-briefing` on a template
        # that also declares it yields TWO rows — there is no
        # UNIQUE(agent_name, name) index (and adding one is a dual-track schema
        # change that would fail on installs already holding duplicates), so
        # idempotency has to be an explicit read-then-skip in the caller that
        # runs second. Failing open on a read error preserves the pre-#89
        # behaviour (create everything) rather than silently dropping a
        # manifest's schedules.
        try:
            existing_names = {
                s.name for s in db.list_agent_schedules(final_name)
            }
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"Could not read existing schedules for {final_name} "
                f"({e}); manifest schedules will be created unfiltered"
            )
            existing_names = set()

        for schedule_data in config.schedules:
            if schedule_data["name"] in existing_names:
                logger.info(
                    f"Skipping schedule '{schedule_data['name']}' for "
                    f"{final_name}: a schedule of that name already exists"
                )
                continue

            # ent#126: the manifest -> ScheduleCreate mapping is shared with
            # `resolve_schedule_previews`, so the dry-run preview shows exactly
            # the schedules (and `enabled` states) this writer will create.
            # NOTE (ent#89 merge): the skip above is a DEPLOY-side check the
            # preview cannot make — see `resolve_schedule_previews`.
            schedule_create = _build_schedule_create(schedule_data)

            # Create schedule in database
            schedule = db.create_schedule(
                agent_name=final_name,
                username=owner_username,
                schedule_data=schedule_create
            )

            if schedule:
                schedules_count += 1
                existing_names.add(schedule_data["name"])
                logger.info(f"Created schedule '{schedule_data['name']}' for {final_name}")
                # Dedicated scheduler syncs from database automatically
            else:
                logger.warning(f"Failed to create schedule '{schedule_data['name']}' for {final_name}")

    return schedules_count


# ============================================================================
# ORG-001 Phase 4: Tags and System View Functions
# ============================================================================

def _manifest_default_resources() -> dict:
    """The default resources a manifest agent gets when it declares none (#2373).

    Deploy hardcoded `{"cpu": "2", "memory": "4g"}` while `_preflight_template`
    validated against `settings_service.get_agent_default_resources()`, so
    preview and deploy disagreed the moment an admin moved the fleet default.
    Both now resolve through the create path's own `_get_default_resource`.

    Imported lazily for the same reason `_default_create_agent_fn` is:
    `agent_service.crud` imports back into this module's neighbourhood.
    """
    from services.agent_service.crud import _get_default_resource
    return {"cpu": _get_default_resource("cpu"),
            "memory": _get_default_resource("memory")}


@dataclass(frozen=True)
class SystemMembership:
    """The membership answer, with the two facts a DESTRUCTIVE consumer needs.

    `system_member_names` returns `List[str]`, which is everything `get_system`,
    `restart_system` and `export_manifest` need and is kept unchanged for them.
    It discards two things, and both matter only once the verb deletes:

    * `tags_readable` — the body below deliberately DEGRADES to the raw prefix
      when the tag read fails, and that ranking is argued at length there for
      `restart`: over-capture restarts one extra container and logs it, while
      under-capture restarts a subset and reports success. A verb that DELETES
      inverts the cheap half — over-capture removes an innocent agent's
      container, and recovery is an admin incident rather than a log line — so
      such a consumer can REFUSE on unverified membership instead. Exposing the
      flag is what lets it rank the two errors at its own call site rather than
      forking this predicate into a fourth rule (ent#454).
    * `evidence` — WHY each name is a member. The prefix fallback's documented
      residual (`acme` may capture `acme-extra-worker`) is invisible in a flat
      name list; with per-member evidence a caller can show "matched by name
      only, not tagged by a deploy" and let the operator opt that member out.
    """

    members: List[str]
    tags_readable: bool = True
    # name -> "tag" | "prefix" | "both". Keyed only for actual members.
    evidence: Dict[str, str] = field(default_factory=dict)


def system_member_names(system_name: str, agent_names: List[str]) -> List[str]:
    """Which agents belong to `system_name` (#2373) — names only.

    A thin wrapper over `system_membership`, which owns the body. Deliberately
    NOT a second implementation: three copies of a wrong rule is what made
    #2373 a bug in three places, and the teardown verb (ent#454) reads the same
    body through the structured entry point rather than adding a fourth.
    """
    return system_membership(system_name, agent_names).members


def system_membership(system_name: str, agent_names: List[str],
                      naming: Optional[str] = None) -> SystemMembership:
    """Which agents belong to `system_name` (#2373).

    THE ONE membership predicate. `get_system`, `restart_system` and
    `export_manifest` each matched `startswith(f"{system_name}-")`, so an
    operation on `acme` also captured every agent of a system named
    `acme-extra` — including `restart`, which stops and starts containers. Three
    copies of a wrong rule; this is one rule, and it is also the prerequisite
    for the system teardown verb, where the same collision would delete.

    Tags first, because `deploy_manifest` already applies the system name as a
    tag to every member (`configure_tags`) — that is a RECORD of membership,
    where a name prefix is an inference from a naming convention.

    The prefix is kept only as a fallback for systems deployed before tagging,
    and while the tags are READABLE it is narrowed: an agent is excluded when it
    carries some other tag `T` whose own prefix claims it
    (`name.startswith(f"{T}-")`). So an `acme-extra` agent, tagged by its own
    deploy, is never captured by an operation on `acme`.

    When the tag read FAILS there is nothing left to narrow with, and the body
    explains at length why every attempt to narrow on name shape or roster
    shape instead lost members of a healthy system. That path degrades to the
    raw prefix.

    Residual, stated rather than hidden: two systems where one name is a prefix
    of the other are ambiguous whenever no tag distinguishes them — deployed
    before tagging, or during a tag-read outage. Tagging is what removes the
    ambiguity, and every system deployed since ent#124 has it.

    `naming` (#4131): under `bare` a prefix is no evidence of anything, so the
    prefix step is dropped and membership is the tag. Only apply knows the
    naming (it holds the manifest). With `None` (restart, get, export: nothing
    stores the naming) bare is INFERRED the way export infers it — tags
    readable and every tagged member unprefixed — and the prefix step is then
    dropped too; a prefixed system keeps the union above. The tag read still
    runs under `bare`, so an outage reports `tags_readable=False` (apply
    refuses) instead of adopting over a guess.
    """
    if naming is not None and naming not in MANIFEST_NAMING_MODES:
        raise ValueError(
            f"Invalid naming '{naming}': naming must be 'prefixed' or 'bare'"
        )
    if not system_name or not agent_names:
        return SystemMembership(members=[])
    tags_readable = True
    try:
        tags_by_agent = db.get_tags_for_agents(list(agent_names)) or {}
    except Exception as e:  # noqa: BLE001 — membership must not 500 on a tag read
        logger.warning("system membership: tag read failed (%s); using prefix", e)
        tags_by_agent = {}
        tags_readable = False

    # UNION, not tag-exclusive (review blocker). `if tagged: return tagged` made
    # ONE tagged member hide every other one: `[acme-web, acme-db, acme-worker]`
    # with only `acme-worker` tagged resolved to a single agent. Reachable three
    # ways, none exotic — `PUT /api/agents/{n}/tags` is a full-set replacement,
    # an agent added after deploy is untagged, and `configure_tags` sits inside a
    # try/except so a mid-loop raise still reports "deployed". `restart_system`
    # then restarts a subset and calls it success; `export_manifest` writes an
    # incomplete backup and calls it one. Silent partial success on a fleet-wide
    # verb is worse than the prefix collision this function exists to fix.
    tagged = [n for n in agent_names if system_name in (tags_by_agent.get(n) or [])]

    prefix = f"{system_name}-"
    if naming is None and tags_readable and tagged and not any(
            n.startswith(prefix) for n in tagged):
        naming = "bare"  # #4131 (D): export's own inference
    narrowed = []
    for name in agent_names:
        if naming == "bare":
            break  # #4131: no prefix step for a bare system
        if not name.startswith(prefix) or name in tagged:
            continue
        # A longer sibling system's member (`acme-extra-worker` under `acme`) is
        # excluded by its own tag. With the tags UNREADABLE we cannot show that,
        # and the old code's empty dict made `claimed_elsewhere` unconditionally
        # False — degrading to the RAW prefix and re-opening #2373 through its
        # own error path. So on that path the narrowing is done structurally
        # instead: a name whose remainder still looks like `<something>-<rest>`
        # may belong to a longer system, and membership we cannot justify is
        # dropped rather than assumed.
        if tags_readable:
            excluded = any(
                t != system_name and name.startswith(f"{t}-")
                for t in (tags_by_agent.get(name) or [])
            )
        else:
            # #2373 review pass 4: with tags unreadable this degrades to the RAW
            # PREFIX, which is what this docstring and the flow doc have always
            # promised. Two narrower rules were tried here and BOTH lost members
            # of a healthy system — the same failure, one door along, twice:
            #
            #   1. `"-" in name[len(prefix):]` — exclude any member whose short
            #      name has a hyphen. Strictly narrower than the prefix it
            #      claimed to fall back to: the bundled flagship manifest names
            #      all eleven agents `dd-*`, so `vc-due-diligence` returned 0 of
            #      11 and a healthy fleet read as `404 System not found`.
            #
            #   2. `any(other != name and name.startswith(f"{other}-")
            #          for other in agent_names)` — exclude on roster evidence.
            #      Measured: system `acme` with roster
            #      `[acme-api, acme-api-worker, acme-web]` dropped
            #      `acme-api-worker`, an ordinary member whose manifest key is
            #      `api-worker` sitting beside key `api`; and an agent named
            #      literally `acme` anywhere on the roster is a prefix of EVERY
            #      member, so the whole system resolved to `[]`.
            #
            # There is no third rule, because the distinction does not exist in
            # the names: `acme-extra-worker` is `worker` of `acme-extra` or
            # `extra-worker` of `acme`, and nothing but a tag can say which. So
            # this is a choice between two errors, and the ordering is the one
            # stated above — losing a healthy system entirely is worse than
            # briefly over-capturing on an error path. `restart_system` shares
            # this predicate, and a subset restarted while reporting success is
            # the silent partial success the union comment above condemns.
            #
            # Residual, on the unreadable-tag path only: `acme` may capture
            # `acme-extra-worker`. That is the documented pre-#2373 behaviour,
            # unchanged, and it ends the moment the tag read recovers.
            excluded = False
        if not excluded:
            narrowed.append(name)

    # Roster order, not tag-then-prefix: the caller renders and restarts in this
    # order, and a membership set that reshuffles on a tag edit is a surprise.
    tagged_set = set(tagged)
    members = tagged_set | set(narrowed)
    ordered = [n for n in agent_names if n in members]

    # Evidence is derived from the two sets that already decided membership, so
    # it cannot disagree with them: `both` is a tagged member the prefix would
    # ALSO have claimed, and it is a distinct answer from `tag` because only the
    # latter says "this member is invisible to a name-based rule". `prefix` is
    # the one a destructive caller renders as "matched by name only".
    evidence = {
        n: ("both" if n.startswith(prefix) else "tag") if n in tagged_set else "prefix"
        for n in ordered
    }
    return SystemMembership(
        members=ordered, tags_readable=tags_readable, evidence=evidence
    )


def configure_tags(
    system_name: str,
    agent_names: Dict[str, str],  # {short_name: final_name}
    agents_config: Dict[str, SystemAgentConfig],
    default_tags: Optional[List[str]] = None
) -> int:
    """
    Configure tags for all agents.

    - system_prefix is automatically added as a tag to all agents
    - default_tags (from manifest) are added to all agents
    - per-agent tags (from agent config) are added to specific agents

    Args:
        system_name: The system name prefix (auto-applied as tag)
        agent_names: Mapping of short names to final agent names
        agents_config: Agent configurations from manifest
        default_tags: Default tags to apply to all agents

    Returns:
        Total number of tags configured
    """
    tags_count = 0

    for short_name, config in agents_config.items():
        final_name = agent_names.get(short_name)
        if not final_name:
            continue

        # Build combined tag list
        combined_tags = []

        # 1. Auto-apply system_prefix as tag (always first)
        combined_tags.append(system_name)

        # 2. Add default_tags (from manifest root)
        if default_tags:
            combined_tags.extend(default_tags)

        # 3. Add per-agent tags
        if config.tags:
            combined_tags.extend(config.tags)

        # Normalize and dedupe tags
        normalized_tags = list(set(t.lower().strip() for t in combined_tags if t.strip()))

        if normalized_tags:
            db.set_agent_tags(final_name, normalized_tags)
            tags_count += len(normalized_tags)
            logger.info(f"Configured {len(normalized_tags)} tags for {final_name}: {normalized_tags}")

    return tags_count


# The description `create_system_view` stamps on the view it auto-creates for a
# deploy. It is load-bearing as an IDENTIFIER, not just as prose: nothing
# persists a system↔view link, so the only way to find that view again — to
# remove it with the system (ent#454), or to tell it apart from a user-created
# view that merely filters the same tag — is this string plus the system tag in
# `filter_tags`. One constant, formatted by the writer and by every reader, so
# the two cannot drift into two vocabularies for one fact.
async def assign_manifest_skills(
    agent_names: Dict[str, str],
    agents_config: Dict[str, SystemAgentConfig],
    current_user: User,
    *,
    gates_unlanded: Optional[set] = None,
) -> List[str]:
    """Create mode's `skills:` / `skill_sets:` phase (trinity-enterprise#1030).

    Assigns each created member's declared skills, then its sets, through the
    assign routes' sequence. Returns warnings; never raises past one member.
    An agent key assigns only if it holds skills.manage — the skill routes'
    own capability (T8) — and is told what was held back. A name the library
    cannot assign is skipped with the route's refusal code. A skill whose
    declared gate did not land, or a set carrying one, is held back and named
    (ent#753: gated before delivered).
    """
    from dependencies import acting_agent_name, capability_refusal
    from db.capability_grants import CAPABILITY_SKILLS_MANAGE
    from services import skill_assignment_service
    from services.system_apply import gates as apply_gates
    from services.system_apply import skills as apply_skills

    unlanded = gates_unlanded or set()
    warnings: List[str] = []
    wanted = {short: apply_skills.declared(cfg) for short, cfg in agents_config.items()
              if short in agent_names and (cfg.skills or cfg.skill_sets)}
    if not wanted:
        return warnings
    refusal = capability_refusal(current_user, CAPABILITY_SKILLS_MANAGE)
    if refusal is not None:
        held = ", ".join(f"{agent_names[s]}: {', '.join(n + [f'set:{x}' for x in sets])}"
                         for s, (n, sets) in wanted.items())
        warnings.append(f"Skills not assigned: this key does not hold skills.manage "
                        f"({refusal[0]}). Held back: {held}.")
        return warnings
    acting = acting_agent_name(current_user)
    for short, (names, set_names) in wanted.items():
        name = agent_names[short]
        ok = []
        held = apply_gates.unlanded_in(name, names, unlanded)
        for n in names:
            verdict = apply_skills.library_verdict_skill(n)
            if n in held:
                warnings.append(f"Skill '{n}' not assigned to '{name}': "
                                f"{apply_gates.not_written_reason([n])}.")
            elif verdict is None:
                ok.append(n)
            else:
                warnings.append(f"Skill '{n}' not assigned to '{name}': {verdict[0]}.")
        try:
            if ok:
                line = apply_skills.deploy_delivery_warning(
                    name, await skill_assignment_service.assign_and_deliver(
                        name, ok, current_user, acting_agent=acting))
                if line:
                    warnings.append(line)
            for set_name in set_names:
                verdict = apply_skills.library_verdict_set(set_name)
                if verdict is not None:
                    warnings.append(f"Skill set '{set_name}' not assigned to '{name}': "
                                    f"{verdict[0]} ({verdict[1]}).")
                    continue
                held_by_set = apply_skills.set_held_for_gates(name, set_name, unlanded)
                if held_by_set:
                    warnings.append(f"Skill set '{set_name}' not assigned to '{name}': "
                                    f"{apply_gates.not_written_reason(held_by_set)}.")
                    continue
                line = apply_skills.deploy_delivery_warning(
                    name, await skill_assignment_service.assign_set_and_deliver(
                        name, set_name, current_user, acting_agent=acting))
                if line:
                    warnings.append(line)
        except Exception as e:  # noqa: BLE001 — the next member still gets its skills
            reason, _ = _failure_reason(e)
            logger.exception(f"Skill assignment failed for '{name}'")
            warnings.append(f"Failed to assign skills to '{name}': {reason}")
    return warnings


SYSTEM_VIEW_AUTO_DESCRIPTION = "Auto-created for {system_name} system deployment"


def create_system_view(
    system_name: str,
    system_view: SystemViewConfig,
    default_tags: Optional[List[str]],
    owner_id: str
) -> Optional[str]:
    """
    Create a System View for the deployed system.

    The view filters by:
    - system_prefix tag (always included)
    - default_tags (if specified)

    Args:
        system_name: The system name prefix
        system_view: System view configuration from manifest
        default_tags: Default tags to include in filter
        owner_id: User ID for view ownership

    Returns:
        View ID if created, None if failed
    """
    try:
        # Build filter tags
        filter_tags = [system_name]  # Always include system prefix
        if default_tags:
            filter_tags.extend(default_tags)

        # Normalize and dedupe
        filter_tags = list(set(t.lower().strip() for t in filter_tags if t.strip()))

        # Create the view
        view_data = SystemViewCreate(
            name=system_view.name,
            description=SYSTEM_VIEW_AUTO_DESCRIPTION.format(system_name=system_name),
            icon=system_view.icon,
            color=system_view.color,
            filter_tags=filter_tags,
            is_shared=system_view.shared
        )

        view = db.create_system_view(owner_id, view_data)
        if view:
            logger.info(f"Created System View '{system_view.name}' with filter tags: {filter_tags}")
            return view.id
        else:
            logger.warning(f"Failed to create System View '{system_view.name}'")
            return None

    except Exception as e:
        logger.error(f"Error creating System View: {e}")
        return None


async def start_all_agents(agent_names: List[str]) -> Dict[str, str]:
    """
    Start all created agents.

    This triggers Trinity meta-prompt injection with the updated trinity_prompt.

    Args:
        agent_names: List of agent names to start

    Returns:
        Dict of {agent_name: status} where status is 'started' or error message
    """
    from routers.agents import start_agent_internal

    results = {}
    for agent_name in agent_names:
        try:
            result = await start_agent_internal(agent_name)
            results[agent_name] = "started"
            logger.info(f"Started agent '{agent_name}': {result}")
        except Exception as e:
            results[agent_name] = f"error: {str(e)}"
            logger.warning(f"Failed to start agent '{agent_name}': {e}")
            # Continue starting other agents even if one fails

    return results


def _member_short_name(full_name: str, system_name: str,
                       naming: str = "prefixed") -> Optional[str]:
    """The manifest key for a member, or None when it cannot have one.

    #2373 review (C1): a manifest agent key IS the short name, and the short name
    only exists for a member that actually carries the `<system>-` prefix.
    Membership since this change also admits TAG-ONLY members, whose names carry
    no prefix at all — so a blind `name[len(system)+1:]` slice produces garbage:
    `helper` under system `acme` slices to `r`, and two tag-only members under
    `content-production` both slice to `''`, colliding on one dict key.

    Either way the exported manifest fails its own `validate_manifest` on
    re-deploy — the round trip broken by the export, not the import. Returning
    None lets each caller SKIP and report, which is what AC #3 asks for: drop or
    scope the edge, never blind-slice it.

    trinity-enterprise#1030: under `naming: bare` the key IS the full name, so
    every member has one.
    """
    if naming == "bare":
        return full_name
    prefix = f"{system_name}-"
    if not full_name.startswith(prefix):
        return None
    short = full_name[len(prefix):]
    return short or None


def _export_readable(viewer: Optional[User], name: str) -> Dict[str, bool]:
    """Which of a member's governance groups `viewer` may read in an export, by
    the direct read routes' own gates, so an export never says more than they
    do. `grants` and `seat` are owner-tier; `gates` has its own allowlist. No
    principal reads none of them."""
    from fastapi import HTTPException
    from dependencies import assert_skill_gates_readable, get_owned_agent_by_name

    def passes(gate) -> bool:
        if viewer is None:
            return False
        try:
            gate(agent_name=name, current_user=viewer)
            return True
        except HTTPException:
            return False
        except Exception as e:  # noqa: BLE001 — one bad read never loses the export
            logger.warning(f"Failed to check export access to {name}: {e}")
            return False

    owner_tier = passes(get_owned_agent_by_name)
    return {"grants": owner_tier, "seat": owner_tier,
            "gates": passes(assert_skill_gates_readable)}


def _export_resources(name: str, label_resources: Optional[Dict]) -> Optional[Dict]:
    """A member's effective resources, as apply compares them: a stored override
    first, per key, then the label. Exporting the label alone would revert an
    override that is waiting for a restart. Raises on a failed read."""
    stored = db.get_resource_limits(name) or {}
    merged = {**(label_resources or {}), **{k: v for k, v in stored.items() if v}}
    return merged or None


def _export_runtime(agent: Dict) -> Dict[str, str]:
    """A member's `runtime` / `runtime_model`, when a redeploy without them
    would not get the same agent (trinity-enterprise#1383). A Claude Code member
    on an install whose default is Claude Code writes neither, so its export
    reads as it always has. Raises on what it cannot know: a runtime new to this
    build, a member with no container (its row says Claude Code whatever it ran
    on), a model that could not be read."""
    from services import runtime_catalog
    from services.docker_service import read_runtime_model

    if agent.get("needs_start"):
        raise LookupError("no container")
    label = agent.get("runtime")
    if not label:
        return {}  # the caller's row names none: nothing to say
    runtime = runtime_catalog.canonical(label)
    if runtime is None:
        raise ValueError("unknown runtime label")
    if runtime == runtime_catalog.get_default_runtime() == runtime_catalog.FALLBACK_RUNTIME:
        return {}
    model = read_runtime_model(agent["name"], strict=True)
    return {"runtime": runtime, **({"runtime_model": model} if model else {})}


def export_manifest(system_name: str, agents: List[Dict], *,
                    naming: Optional[str] = None,
                    viewer: Optional[User] = None) -> str:
    """
    Export a system as a YAML manifest.

    Args:
        system_name: The system prefix
        agents: List of agent dictionaries from Docker
        naming: trinity-enterprise#1030 — `prefixed` or `bare` overrides; None
            infers `bare` when no member carries the `<system>-` prefix and
            `prefixed` otherwise (today's export, unprefixed members omitted)
        viewer: the caller. Grants, gates and seats appear only where the direct
            read routes would show them to it; what is withheld is named.

    Returns:
        YAML string representing the system configuration. When members were
        omitted, the first line is a `# unobserved:` comment naming them: a
        text diff sees it, the parser does not.
    """
    if naming is not None and naming not in MANIFEST_NAMING_MODES:
        raise ValueError(
            f"Invalid naming '{naming}': naming must be 'prefixed' or 'bare'"
        )
    if naming is None:
        # Unambiguous only when NO member carries the prefix; all-prefixed and
        # mixed both keep today's export.
        naming = "bare" if agents and all(
            _member_short_name(a['name'], system_name) is None for a in agents) else "prefixed"

    # #2373: the members, resolved ONCE through the shared predicate. The
    # permission branches below decide what is "inside the system", and they
    # must agree with `get_system`/`restart_system` about that — the caller
    # already filtered `agents`, so this is the same set, named so the
    # comprehensions can test membership instead of re-deriving it from a prefix.
    # #2373 review pass 4 (I1): the CALLER already resolved membership —
    # `routers/systems.py` filters `system_agents` through this same predicate
    # before calling here. Re-deriving it was a second tag read per export, and
    # worse: if that read degraded where the first had not, `member_names` would
    # be a strict subset of `agents` and permission edges to real members would
    # be dropped from the backup in silence.
    member_names = {a['name'] for a in agents}
    # #4132: by name, so two exports of one system are byte-identical whatever
    # order the roster read returned — members, edges and every header list
    # follow this order.
    agents = sorted(agents, key=lambda a: a['name'])

    # Extract short names (remove system prefix)
    agent_configs = {}
    # Agents with no template label, whose manifest entry is inferred (#1759).
    templateless: List[str] = []
    # Members that carry no `<system>-` prefix — tag-only membership (review
    # blocker). The slice below assumes the prefix, and tag-first membership
    # broke that: `acme` + `helper` sliced to `'r'`, and `content-production` +
    # `bot` and `assistant` BOTH sliced to `''`, colliding as a dict key so one
    # agent silently overwrote the other — and `''` fails `validate_manifest`'s
    # name regex, so the export could not re-deploy. That is the same "export
    # broke its own round trip" class this change set out to fix.
    #
    # Skipped and REPORTED, following #1759's `templateless` precedent right
    # here: a manifest that silently loses an agent is worse than one that names
    # what it could not represent. Renaming them into the prefix would rewrite
    # the fleet from an export path.
    unprefixed: List[str] = []
    # trinity-enterprise#1030: reads that failed, named in a `# unobserved:`
    # header so an export never reads as "nothing here" when it means "unknown".
    unobserved_reads: List[str] = []
    withheld: List[str] = []
    # #4132: members whose person seats an export can never state.
    person_seats_unread: List[str] = []
    prefix = f"{system_name}-"
    for agent in agents:
        full_name = agent['name']
        # ONE rule for "what is this member's manifest key", shared with both
        # permission loops (#2373 review C1) — a guarded slice here and a blind
        # one there is exactly how the two loops drifted apart.
        short_name = _member_short_name(full_name, system_name, naming)
        if short_name is None:
            unprefixed.append(full_name)
            continue

        # #1759: `or`, NOT a `.get` default. Every Blank Agent's dict carries
        # `"template": None` (routers/agents.py builds the label as
        # `config.template or ''` then `or None`), and `dict.get(key, default)`
        # returns the default only when the key is ABSENT — so the old
        # `local:business-assistant` fallback was unreachable dead code, and
        # blank agents have always exported `template: null`. Since
        # `SystemAgentConfig.template` is a non-Optional `str`, redeploying
        # such a manifest already failed Pydantic validation; and
        # `config/agent-templates/business-assistant` has never existed. This
        # is a pre-existing broken round-trip on the platform's most common
        # agent type, not a regression introduced by the create-time gate.
        # `local:default` is the truthful representation of a template-less
        # agent (a real, minimal template) — a product template like
        # `local:scout` would fabricate provenance.
        template = agent.get('template') or None
        if template is None:
            templateless.append(full_name)
            template = 'local:default'

        # Get agent details
        config = {
            "template": template
        }

        # Effective resources. An unreadable override is named, never replaced
        # by the label, which could revert it on re-apply.
        try:
            resources = _export_resources(full_name, agent.get('resources'))
            if resources:
                config["resources"] = dict(sorted(resources.items()))
        except Exception as e:
            logger.warning(f"Failed to get the resources of {full_name}: {e}")
            unobserved_reads.append(f"resources of {full_name}")

        # trinity-enterprise#1383: what the member runs on. Create-only on apply.
        try:
            config.update(_export_runtime(agent))
        except Exception as e:
            logger.warning(f"Failed to get the runtime of {full_name}: {type(e).__name__}")
            unobserved_reads.append(f"runtime of {full_name}")

        readable = _export_readable(viewer, full_name)
        withheld.extend(f"{group} of {full_name}" for group, ok in readable.items() if not ok)

        # trinity-enterprise#704: `kind` round-trips (PR #3022 review). `kind`
        # is not persisted, so it is read back from the binding: a pull-only
        # git member (source mode, not auto-pushing — fork-to-own is source
        # mode AND auto-pushes) exports as a deployment, so a redeploy never
        # hands it the agent default's working branch + auto-push. An agent
        # that pushes, or has no git binding, exports no `kind` (the default).
        try:
            git_config = db.get_git_config(full_name)
            if (git_config is not None and git_config.source_mode
                    and not getattr(git_config, "auto_sync_enabled", False)):
                config["kind"] = "deployment"
        except Exception as e:
            logger.warning(f"Failed to get git config for {full_name}: {e}")

        # Get folders config from database. #4128: `get_agent_folder_config`
        # never existed, and the row is a pydantic model, not a dict — the read
        # apply's snapshot makes, by attribute. A failed read is named: an
        # absent `folders` would otherwise read as "both off".
        try:
            folder_config = db.get_shared_folder_config(full_name)
            if folder_config is not None and (folder_config.expose_enabled or folder_config.consume_enabled):
                config["folders"] = {
                    "expose": bool(folder_config.expose_enabled),
                    "consume": bool(folder_config.consume_enabled)
                }
        except Exception as e:
            logger.warning(f"Failed to get folder config for {full_name}: {e}")
            unobserved_reads.append(f"folders of {full_name}")

        # Get schedules from database
        try:
            schedules = db.list_agent_schedules(full_name)
            if schedules:
                config["schedules"] = [
                    {
                        "name": s.name,
                        "cron": s.cron_expression,
                        "message": s.message,
                        "enabled": bool(s.enabled),
                        "timezone": s.timezone,
                        # #4151: only when set, so an agent-default row
                        # exports (and round-trips) exactly as before.
                        **({"model": s.model} if getattr(s, "model", None) else {}),
                    }
                    for s in sorted(schedules, key=lambda s: s.name)
                ]
        except Exception as e:
            logger.warning(f"Failed to get schedules for {full_name}: {e}")

        # ORG-001 Phase 4: Get tags from database
        try:
            agent_tags = db.get_agent_tags(full_name)
            # Filter out the system prefix tag (auto-applied on import)
            # so export shows only explicitly configured tags
            non_prefix_tags = sorted(t for t in agent_tags if t != system_name)
            if non_prefix_tags:
                config["tags"] = non_prefix_tags
        except Exception as e:
            logger.warning(f"Failed to get tags for {full_name}: {e}")

        # trinity-enterprise#1030: individual skill assignments and held sets.
        # A failed read is NAMED in the text, never an absent key, which a
        # reconciler would read as "assign nothing".
        try:
            from services.system_apply import skills as apply_skills
            skill_names, set_names = apply_skills.read_member(full_name)
            if skill_names:
                config["skills"] = skill_names
            if set_names:
                config["skill_sets"] = set_names
        except Exception as e:
            logger.warning(f"Failed to get skills for {full_name}: {e}")
            unobserved_reads.append(f"skills of {full_name}")

        # trinity-enterprise#1030 CP2: held admin capabilities.
        if readable["grants"]:
            try:
                from services.system_apply import grants as apply_grants
                grant_names = apply_grants.read_member(full_name)
                if grant_names:
                    config["grants"] = grant_names
            except Exception as e:
                logger.warning(f"Failed to get grants for {full_name}: {e}")
                unobserved_reads.append(f"grants of {full_name}")

        # trinity-enterprise#1030 CP3: the explicit approval map. Library
        # defaults and tombstones are state the library drives, not target
        # state, so only `set` rows are the manifest's.
        if readable["gates"]:
            try:
                from services.system_apply import gates as apply_gates
                gate_map = apply_gates.export_member(full_name)
                if gate_map:
                    config["gates"] = gate_map
            except Exception as e:
                logger.warning(f"Failed to get gates for {full_name}: {e}")
                unobserved_reads.append(f"gates of {full_name}")

        # trinity-enterprise#1030 CP4: the seat the agent holds, when an
        # assignment module can say. Person seats are not exported: the seam
        # answers per seat and never lists who fills what.
        if readable["seat"]:
            try:
                from services.system_apply import seats as apply_seats
                held_seat = apply_seats.export_member(full_name)
                if held_seat:
                    config["seat"] = held_seat
            except apply_seats.SeatUnobserved:
                # No provider can say: named in the text like a failed read, but
                # an expected state of the install, so not logged.
                unobserved_reads.append(f"seat of {full_name}")
            except Exception as e:
                logger.warning(f"Failed to get the seat of {full_name}: {e}")
                unobserved_reads.append(f"seat of {full_name}")
        # #4132: the seam answers per seat and never lists who fills what, so
        # the person seats a member needs can never be read back — for any
        # caller, so the line names every member, not only seat-readable ones.
        person_seats_unread.append(full_name)

        agent_configs[short_name] = config

    if templateless:
        # `export_manifest` returns a bare YAML string (routers/systems.py), so
        # there is no structured field to carry this — a log line is the only
        # non-contract-breaking channel (#1759).
        logger.warning(
            "Exported system '%s': %d agent(s) have no template label; their "
            "manifest entry was inferred as 'local:default': %s",
            system_name, len(templateless), ", ".join(sorted(templateless)),
        )

    if unprefixed:
        # Same channel and same reason as `templateless` above: the function
        # returns a bare YAML string, so a log line is the only way to say this
        # without breaking the contract. WARNING rather than INFO because the
        # export is incomplete — an operator restoring from it gets a smaller
        # system than the one they exported, and nothing else says so.
        logger.warning(
            "Exported system '%s': %d member(s) carry no '%s' prefix and were "
            "OMITTED — a manifest agent key is the short name, which cannot be "
            "derived for them: %s",
            system_name, len(unprefixed), prefix, ", ".join(sorted(unprefixed)),
        )

    # Build manifest dict
    manifest_dict = {
        "name": system_name,
        "description": f"Exported system configuration for {system_name}",
        "agents": agent_configs
    }
    if naming == "bare":
        # trinity-enterprise#1030: emitted only for bare, so a prefixed
        # export's text is today's.
        manifest_dict = {"name": system_name, "naming": "bare",
                         **{k: v for k, v in manifest_dict.items() if k != "name"}}

    # Get permissions (try to detect preset pattern). Read through
    # `get_permitted_agents` (target names), the facade method apply's
    # snapshot uses; `get_agent_permissions` never existed, so until
    # trinity-enterprise#1030 every export dropped this block behind a
    # WARNING.
    #
    # #4128: ONE pass over every member. The block used to probe `agents[0]`
    # and only looked further if that member had edges, so a system whose
    # first member had none exported no edges at all. Edges are filtered to
    # members before anything is compared (#2373: an edge leaving the system
    # cannot be represented), and the mesh is stated over the members that
    # have a manifest key — a tag-only member has none and the header names it.
    try:
        edges: Dict[str, List[str]] = {}
        for agent in agents:
            short_name = _member_short_name(agent['name'], system_name, naming)
            if short_name is None:
                continue
            targets = {
                _member_short_name(target, system_name, naming)
                for target in db.get_permitted_agents(agent['name'])
                if target in member_names
            }
            edges[short_name] = sorted(t for t in targets if t is not None and t != short_name)

        keyed = set(edges)
        # Fewer than two keyed members is never a mesh: with no edge to state,
        # `full-mesh` would read as a claim about the topology.
        if len(keyed) >= 2 and all(set(v) == keyed - {k} for k, v in edges.items()):
            manifest_dict["permissions"] = {"preset": "full-mesh"}
        elif any(edges.values()):
            manifest_dict["permissions"] = {"explicit": {k: v for k, v in edges.items() if v}}

    except Exception as e:
        logger.warning(f"Failed to export permissions for system {system_name}: {e}")
        # trinity-enterprise#1030: an absent `permissions:` reads as "no
        # edges"; say in the text that they were not read.
        manifest_dict.pop("permissions", None)
        unobserved_reads.append("permissions")

    # #2373: the instance-global `trinity_prompt` is NOT exported.
    #
    # It was injected as the manifest's `prompt:`, so deploying an exported
    # manifest on another instance overwrote THAT instance's platform-wide
    # prompt with this one's — a fleet-wide side effect from what reads like a
    # copy of one system. Nothing records whether the source system ever set a
    # prompt, so there is no honest way to tell "this system's prompt" from
    # "whatever this instance happens to have configured"; the only correct
    # export of an unknown is to omit it.

    # Convert to YAML
    yaml_output = yaml.dump(manifest_dict, default_flow_style=False, sort_keys=False, allow_unicode=True)

    if person_seats_unread:
        yaml_output = (f"# unobserved: person seats are not exported (the assignment module "
                       f"answers per seat and never lists them): "
                       f"{', '.join(person_seats_unread)}\n" + yaml_output)
    yaml_output = DECLARED_ONLY_EXPORT_HEADER + "\n" + yaml_output  # CP5, T6 = A
    if withheld:
        # The same line whether or not anything is held: it reports the caller's
        # reach, never the member's state.
        yaml_output = (f"# unobserved: not readable by this caller: {', '.join(withheld)}\n"
                       f"{yaml_output}")
    if unobserved_reads:
        yaml_output = (f"# unobserved: could not be read: {', '.join(unobserved_reads)}\n"
                       + yaml_output)
    if unprefixed:
        # trinity-enterprise#1030: the log line above reaches an operator; a
        # reconciler diffing this text against its committed file needs the
        # omission IN the text. A comment, so the parser never sees it.
        yaml_output = (
            f"# unobserved: members omitted (no '{prefix}' prefix): "
            f"{', '.join(sorted(unprefixed))}\n" + yaml_output
        )

    return yaml_output


# ============================================================================
# Deploy orchestration (moved verbatim from routers/systems.py, ent#124 —
# Invariant #1: a service (the first-run seeder) must reuse the deploy pipeline
# without importing a router; #1578 precedent)
# ============================================================================

# ============================================================================
# ent#126: bundled-manifest catalog (read-only)
#
# `config/manifests/` is bind-mounted read-only into the backend at
# /app/config/manifests by BOTH compose files, and WORKDIR is /app. Until now
# the only code reading that directory was the first-run seeder, against one
# hard-coded filename. These two functions turn it into a catalog the UI can
# offer as "pick a system to install".
# ============================================================================

# Env-overridable because the bare relative default is correct at runtime
# (WORKDIR /app + the :ro mount) but CWD-dependent under pytest — and a catalog
# that silently returns [] because the CWD differs is a silent failure. Read at
# CALL time, not import, so a test (or an operator) can point it elsewhere
# without reloading the module.
MANIFESTS_DIR_ENV = "TRINITY_MANIFESTS_DIR"
_DEFAULT_MANIFESTS_DIR = "config/manifests"

_MANIFEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MANIFEST_SUFFIXES = (".yaml", ".yml")
# Generous for a real manifest name, and short enough that `{id}.yaml` can never
# reach the filesystem's own NAME_MAX. Without this an over-long id escapes as
# OSError(ENAMETOOLONG) from `os.open` and surfaces as a bare 500 instead of the
# 400 that a malformed id deserves.
_MANIFEST_ID_MAX_LEN = 128


def _manifests_dir() -> Path:
    return Path(os.getenv(MANIFESTS_DIR_ENV) or _DEFAULT_MANIFESTS_DIR)


def _resolve_manifest_path(manifest_id: str) -> Path:
    """Map a manifest id onto a confined path under the manifests dir.

    Raises ValueError on anything that is not a plain, in-directory id — the
    router maps that to 400.

    Layered on purpose, because no single check here is sufficient:

    1. Character allowlist. Rejects `/`, backslashes, NUL and (being ASCII-only)
       Unicode homoglyph tricks. FastAPI has already percent-decoded the path
       parameter, so `%2e%2e%2f` arrives as `../` and is caught here.
    2. EXPLICIT rejection of "", ".", ".." and any id containing "..". The regex
       above does NOT do this — `.` is inside the character class, so `..` and
       `...` match it happily. Relying on the regex for traversal is the mistake
       #1759 taught (a guard tested against 9 leak shapes missed 8).
    3. The suffix is ours by construction: the id is a STEM and we append
       `.yaml`/`.yml` ourselves, so a caller cannot steer the extension at all.
       A trailing `.yaml`/`.yml` in the id is tolerated and stripped, so both
       `default-system` and `default-system.yaml` address the same file.
    4. `.resolve()` both sides, then `is_relative_to`. This is what actually
       defeats a symlink inside the directory pointing outside it.
    """
    raw = (manifest_id or "").strip()
    if not raw or not _MANIFEST_ID_RE.match(raw):
        raise ValueError(
            "Invalid manifest id: must be letters, digits, dot, underscore or hyphen"
        )
    if len(raw) > _MANIFEST_ID_MAX_LEN:
        raise ValueError(
            f"Invalid manifest id: longer than {_MANIFEST_ID_MAX_LEN} characters"
        )
    # Tolerate (and normalise away) an explicit extension before the dot checks.
    lowered = raw.lower()
    for suffix in _MANIFEST_SUFFIXES:
        if lowered.endswith(suffix):
            raw = raw[: -len(suffix)]
            break
    if raw in ("", ".", "..") or ".." in raw:
        raise ValueError("Invalid manifest id: path traversal is not allowed")

    base = _manifests_dir().resolve()
    for suffix in _MANIFEST_SUFFIXES:
        entry = base / f"{raw}{suffix}"
        candidate = entry.resolve()
        if not candidate.is_relative_to(base):
            # A symlink inside the directory pointing outside it.
            raise ValueError("Invalid manifest id: resolves outside the manifests directory")
        # Parity with `list_bundled_manifests`, which skips symlinks outright.
        # Checked on the UNRESOLVED entry, because `.resolve()` has already erased
        # the link. Without this, a symlink whose target happens to be inside the
        # directory is invisible in the catalog yet readable by id — the two routes
        # would disagree about what the catalog contains, and "not listed" would
        # stop meaning "not served".
        if entry.is_symlink():
            raise ValueError("Invalid manifest id: symlinked manifests are not served")
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"No bundled manifest '{manifest_id}'")


def _read_manifest_text(path: Path) -> str:
    """Read a confined manifest path safely.

    Opened ONCE and fstat'd through that same descriptor, rather than
    stat-then-read: `config/manifests` is a host bind mount in both compose
    files, so a swap or a growth between a separate stat and a later read is a
    real window, and the file that was checked must be the file that is read.

    `O_NOFOLLOW` refuses a symlinked final component (the confinement check in
    `_resolve_manifest_path` covers where a symlink POINTS; this covers the
    TOCTOU race on the link itself), and at most `cap + 1` bytes are read so an
    oversized file is detected without being slurped into memory first.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Not a regular file")
        if st.st_size > MANIFEST_MAX_BYTES:
            raise ValueError(
                f"Manifest is larger than {MANIFEST_MAX_BYTES} bytes"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1  # ownership transferred to the file object
            raw = fh.read(MANIFEST_MAX_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > MANIFEST_MAX_BYTES:
        raise ValueError(f"Manifest is larger than {MANIFEST_MAX_BYTES} bytes")
    return raw.decode("utf-8")


def _assess_manifest(yaml_text: str) -> Tuple[Optional[SystemManifest], bool, Optional[str]]:
    """Run the FULL three-stage check a deploy would run. -> (manifest, valid, reason)

    `parse_manifest` alone is not a validity check: it accepts invalid system and
    agent names, unsupported template prefixes and bogus permission presets.
    So a card marked "valid" on parsing alone would still fail to
    deploy. All three stages run — parse, validate, and the same side-effect-free
    template/resource/schedule preflight the dry-run uses — and the field is called
    `valid` only because all three ran. If this is ever reduced to parsing, rename
    it `parseable`.

    Every `reason` leaves here through `_failure_reason`, the same exit point the
    deploy report's `failed[].reason` uses — credential-sanitized, URL-userinfo
    redacted and length-capped. A raw `str(e)` would be neither: PyYAML's parse
    errors ECHO the offending source line (verified), and `validate_manifest`
    interpolates manifest-supplied values, so an uncapped reason grows with the
    file. Nothing a `creator` cannot already read via `GET /manifests/{id}`, which
    returns the raw YAML — but the catalog is the surface most likely to be widened
    to a looser role later, and this is the field a reader would trust.
    """
    try:
        manifest = parse_manifest(yaml_text)
    except Exception as e:  # noqa: BLE001
        return None, False, _failure_reason(e)[0]

    try:
        validate_manifest(manifest)
    except Exception as e:  # noqa: BLE001
        return manifest, False, _failure_reason(e)[0]

    # Base names, not `_N`-resolved ones: suffixing is a deploy-time concern and
    # resolving it here would mean a DB round trip per agent per card.
    blockers = [
        f"{short}: {failure.reason}"
        for short, failure in (
            (
                short,
                _preflight_template(
                    member_name(manifest, short), short, cfg.template, cfg.resources
                )[0],
            )
            for short, cfg in manifest.agents.items()
        )
        if failure is not None
    ]
    if blockers:
        # Each `failure.reason` is already capped; the JOIN of N of them is not.
        return manifest, False, "; ".join(blockers)[:_REASON_MAX_LEN]

    deployed_names = {
        short: member_name(manifest, short)
        for short, cfg in manifest.agents.items()
        if cfg.deploy
    }
    try:
        resolve_schedule_previews(deployed_names, manifest.agents)
    except Exception as e:  # noqa: BLE001
        return manifest, False, _failure_reason(e)[0]

    return manifest, True, None


def _summarize_manifest(path: Path, yaml_text: str) -> BundledManifestSummary:
    """Build one catalog entry. Never raises."""
    manifest, valid, reason = _assess_manifest(yaml_text)
    summary = BundledManifestSummary(
        id=path.stem,
        filename=path.name,
        valid=valid,
        reason=reason,
    )
    if manifest is None:
        return summary

    summary.name = manifest.name
    summary.description = manifest.description
    summary.agent_count = len(manifest.agents)
    summary.templates = sorted({c.template for c in manifest.agents.values() if c.template})
    summary.schedule_count = sum(
        len(c.schedules or []) for c in manifest.agents.values()
    )
    # A top-level `prompt:` OVERWRITES the platform-wide trinity_prompt for every
    # agent, so the UI needs it up front to gate deploy behind an acknowledgement.
    summary.sets_prompt = bool(manifest.prompt)
    summary.permissions_preset = (
        manifest.permissions.preset if manifest.permissions else None
    )
    try:
        summary.already_deployed = any(
            agent_exists(name) for name in declared_names(manifest).values()
        )
    except Exception:  # noqa: BLE001 — a DB hiccup must not blank the catalog
        logger.warning(
            f"Could not determine deployed state for manifest '{path.name}'",
            exc_info=True,
        )
    return summary


def list_bundled_manifests() -> List[BundledManifestSummary]:
    """List the manifests shipped in `config/manifests/` (ent#126).

    Fail-soft per file: an unparseable, invalid or oversized manifest is listed
    with `valid: false` and a short reason rather than 500-ing the request. One
    bad file must not hide the others — that is precisely how a broken bundled
    manifest stays invisible.
    """
    directory = _manifests_dir()
    try:
        entries = sorted(
            child for child in directory.iterdir()
            if child.suffix.lower() in _MANIFEST_SUFFIXES
        )
    except (OSError, FileNotFoundError) as e:
        # A missing directory is an empty catalog, not an error — but say so,
        # because the alternative reading is a silently misconfigured CWD.
        logger.warning(f"Manifest directory '{directory}' is unreadable: {e}")
        return []

    summaries: List[BundledManifestSummary] = []
    seen_ids: set = set()
    for path in entries:
        if path.stem in seen_ids:
            # Both `x.yaml` and `x.yml` present: the id is the stem, so only the
            # first (.yaml, by sort order) is addressable. Say so rather than
            # listing an entry that resolves to a different file.
            logger.warning(
                f"Skipping '{path.name}': manifest id '{path.stem}' is already taken"
            )
            continue
        seen_ids.add(path.stem)
        # Checked BEFORE the read: `_read_manifest_text` opens with O_NOFOLLOW and
        # would fail on a symlink anyway, but as an unexplained ELOOP listed as a
        # broken manifest. A symlink is not a broken file, it is a file we decline
        # to serve, and the reason should say that.
        if path.is_symlink():
            logger.warning(f"Skipping '{path.name}': symlinked manifests are not served")
            continue
        try:
            text = _read_manifest_text(path)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not read bundled manifest '{path.name}': {e}")
            summaries.append(BundledManifestSummary(
                id=path.stem, filename=path.name, valid=False,
                reason=_failure_reason(e)[0],
            ))
            continue
        summaries.append(_summarize_manifest(path, text))
    return summaries


def read_bundled_manifest(manifest_id: str) -> BundledManifestDetail:
    """Read one bundled manifest plus its summary (ent#126).

    Raises ValueError (-> 400) on a malformed id and FileNotFoundError (-> 404)
    on an unknown one.
    """
    path = _resolve_manifest_path(manifest_id)
    text = _read_manifest_text(path)
    summary = _summarize_manifest(path, text)
    return BundledManifestDetail(**summary.model_dump(), manifest=text)


def _default_create_agent_fn():
    """Resolve the agent-create function at call time.

    Deliberately the `routers/agents.py` FACADE — not `services.agent_service
    .crud.create_agent_internal` — because the facade injects `ws_manager`, so
    `agent_created` WebSocket broadcasts keep firing on every deploy path
    (HTTP and first-run seed alike). Lazy call-time import: an import-time edge
    back into a router would be a cycle (same pattern as `start_all_agents`).
    Unit seam: tests patch this function (or pass `create_agent_fn=`).
    """
    from routers.agents import create_agent_internal
    return create_agent_internal


def _preflight_template(
    final_name: str,
    short_name: str,
    template: Optional[str],
    resources: Optional[dict] = None,
) -> Tuple[Optional[SystemDeployFailure], Optional[List[dict]]]:
    """Can this agent's template resolve, with usable resources? (failure or None)

    Also returns the schedules the template declares, the rows create will
    materialize (create's own normalizer, `normalize_declared_schedules`):
    a list for ``local:`` or no template, None for ``github:`` (not probed)
    or a failure. One resolve serves every consumer of a preview
    (trinity-enterprise#984), so `template.yaml` is read once per member.

    Reuses the CREATE path's own resolver and its own validators rather than
    re-deriving "does this template exist" / "is this cpu usable", so the preview
    cannot drift from the deploy: the reason string and status code a caller sees
    here are produced by the same code that will produce them for real (#1841).

    Template scope, deliberately:
      * ``local:`` — resolved (a filesystem read, no side effects). This is
        where the cheap typo lives, and where #1793/#1759 made an unresolvable
        id a hard 404 instead of a silent blank agent.
      * ``github:`` — NOT probed. Validating it means a network call to GitHub
        with the platform PAT on a preview endpoint; slow, rate-limited, and a
        new outbound call on a path that had none. A dry run therefore still
        cannot promise a github-template manifest deploys.
      * no template — valid by construction (creates a bare agent by design).

    Resource validation (ent#126) closes a hole this function used to have. It
    checked template SHAPE only, so a manifest carrying an unusable resource
    value previewed as `valid` and then failed 100% of its agents at create —
    the exact class of defect #1841 exists to prevent, through a different door.
    A shipped bundled manifest had `cpu: 1.0` (an unquoted YAML float, which
    `normalize_cpu` rejects because it compares against the string set
    ``("1","2","4","8","16")``) and every deploy of it returned
    ``status: "failed"`` / HTTP 500 with a clean preview beforehand.

    The values checked are the MERGED ones, mirroring the create path's own
    precedence: `_resolve_local_template` overwrites `config.resources` with the
    template's block when the template declares one (`crud.py`
    ``config.resources = template_data.get("resources", config.resources)``), so
    a manifest value only survives when the template is silent — which is exactly
    the case the bundled manifest hit.

    For a ``github:`` template the merge cannot be computed without the network
    call this function refuses to make, so the manifest's DECLARED values are
    validated instead. That can over-report: if the remote template declares its
    own resources, an invalid manifest value would have been discarded and the
    deploy would have succeeded. Accepted deliberately — the alternative is
    staying silent about a value that is either fatal or dead config, and the fix
    (quote it, or use a supported value) is harmless in both cases.
    """
    # Lazy imports: crud imports service-layer modules, so a module-level import
    # here would close a cycle (same reason `_default_create_agent_fn` is lazy).
    from models import AgentConfig
    from services.agent_service.capabilities import normalize_cpu, normalize_memory
    from services.agent_service.crud import _get_default_resource, _resolve_local_template
    from services.template_schedules import normalize_declared_schedules

    # A throwaway config: `_resolve_local_template` mutates the object it is
    # given (resources/tools/runtime from template.yaml). The manifest's
    # resources are COPIED in rather than handed over, so neither the resolver
    # nor the normalizers below (which write canonical values back) can mutate
    # the parsed manifest during what must stay a read-only preview.
    config = AgentConfig(
        name=final_name, template=template, resources=dict(resources or {})
    )

    schedules: Optional[List[dict]] = None if template else []
    try:
        if template and template.startswith("local:"):
            template_data, _folders = _resolve_local_template(config)
            schedules = normalize_declared_schedules(template_data.get("schedules"))

        # Same validators, same defaults, same actionable messages as create.
        normalize_cpu(config.resources.get("cpu"), _get_default_resource("cpu"))
        normalize_memory(config.resources.get("memory"), _get_default_resource("memory"))
    except Exception as e:  # noqa: BLE001 — mirrors the create loop's catch
        reason, status_code = _failure_reason(e)
        return SystemDeployFailure(
            name=final_name,
            short_name=short_name,
            template=template or "",
            reason=reason,
            status_code=status_code,
        ), None
    return None, schedules


def _platform_worded() -> Tuple[type, ...]:
    """The classes a deploy or apply step raises with the platform's own words
    only: the apply steps' refusals (``<code>: <message>``) and the sentences
    the create path and apply's writes raise past their own catch-alls (lazy:
    the apply modules import this one)."""
    from services.agent_auth import AgentAuthSecretMissing
    from services.assignment_provider import SeatWriterUnavailable
    from services.git_service.provisioning import GitInstanceReservationError
    from services.skill_assignment_service import SkillSetUnresolved
    from services.system_apply import gates, grants, run_limits, seats
    return (gates._Refused, grants._Refused, seats._Refused, run_limits._Refused,
            AgentAuthSecretMissing,
            GitInstanceReservationError, SeatWriterUnavailable, SkillSetUnresolved)


def _failure_reason(exc: Exception) -> Tuple[str, Optional[int]]:
    """Normalize an agent-create exception into a (reason, status_code) pair.

    HTTPException details may be dicts (e.g. QUOTA_EXCEEDED) — prefer their
    'error' field. Reasons are credential-sanitized and URL-userinfo-redacted
    at this exit point because git/GitHub errors can embed PAT-bearing remote
    URLs (learnings 2026-07-14) and the deploy report is a durable response
    surface (trinity-enterprise#125).

    Three kinds of exception keep their words (abilityai/trinity#4284):

    - an HTTPException, whose detail the platform wrote where it raised it;
    - any ValueError. The validators raise one (``ManifestError``,
      ``ScheduleValidationError``, ``normalize_cpu`` / ``normalize_memory``,
      pydantic's ``ValidationError`` from ``ScheduleCreate``) and its text
      tells the manifest's author what to change. A library's ValueError keeps
      its text too (requests' ``InvalidURL`` carries the URL, and
      ``ScheduleValidationError`` quotes croniter's error): the type cannot
      tell the two apart, so that text is only sanitized, redacted and capped
      below, like every reason;
    - the classes in ``_platform_worded``, raised only with the platform's own
      sentences: the apply steps' refusals, whose ``<code>: <message>`` the
      report's readers branch on, and the sentences create and apply's writes
      raise past their own catch-alls.

    Anything else is an unforeseen failure (Docker, the database, the
    filesystem, a library) and answers its class name only: the report is the
    body of a 500 when every member fails (``routers/systems.py``), and that
    text belongs in the log, which gets it here, masked.
    """
    status_code: Optional[int] = None
    if isinstance(exc, HTTPException):
        status_code = exc.status_code
        detail = exc.detail
        if isinstance(detail, dict):
            reason = detail.get("error")
            if not isinstance(reason, str) or not reason:
                reason = json.dumps(detail, default=str)
        else:
            reason = str(detail)
    elif isinstance(exc, (ValueError,) + _platform_worded()):
        reason = str(exc)
    else:
        logger.warning("System manifest step failed: %s", masked_traceback(exc))
        reason = f"{type(exc).__name__} — details in backend logs"
    reason = sanitize_text(redact_url_userinfo(reason))
    return reason[:_REASON_MAX_LEN], status_code


def _configured_preview(cfg: SystemAgentConfig) -> Dict[str, Any]:
    """trinity-enterprise#1030 CP6: what a created member is configured with
    after create — counts per group, for the preview's one line. Empty (no
    key at all) when the member declares none of them. A held-back write is
    named in `warnings`, not here."""
    counts = {
        "skills": len(cfg.skills or []), "skill_sets": len(cfg.skill_sets or []),
        "gates": len(cfg.gates or {}), "grants": len(cfg.grants or []),
        "seat": 1 if cfg.seat else 0, "person_seats": len(cfg.person_seats or []),
    }
    counts = {k: v for k, v in counts.items() if v}
    out: Dict[str, Any] = {"configured": counts} if counts else {}
    if cfg.credentials:
        # trinity-enterprise#1109: the names themselves, so whoever reads the
        # preview back knows what to ask for before apply.
        out["credentials"] = list(cfg.credentials)
    return out


# #4025: what a caller `_caller_passes_admin_gate` refuses gets instead of
# the write. In `warnings[]` because the response contract is pinned (the ent#695
# create-mode golden), as #4130 did for `deploy: false`; the code is apply's.
PROMPT_REQUIRES_ADMIN_WARNING = (
    "prompt_requires_admin: this manifest's `prompt:` is not applied for this "
    "caller. It replaces the platform-wide prompt every agent receives, so only "
    "an admin may set it; the rest of the manifest is unaffected by this."
)


def _caller_passes_admin_gate(current_user: User) -> bool:
    """Would this caller pass the settings route's admin gate, which guards `trinity_prompt`?

    Exactly `assert_admin` with no scope opt-in (#4025): an admin JWT, or an
    admin's `user` / `system` key. A creator, any agent key (one an admin owns
    included: it carries the owner's role, which is how `require_role("creator")`
    and `capability_fence("agents.manage")` admitted it to deploy), a connector
    or a portal-delegate key may not. One predicate for deploy and apply, so the
    two modes cannot disagree about who may change every agent's instructions.
    """
    from dependencies import assert_admin

    try:
        assert_admin(current_user)
    except HTTPException:
        return False
    return True


def _template_row_equals_entry(row: dict, entry: dict) -> bool:
    """Is the row create materializes from the template (`row`, as
    `reconcile_declared_schedules` stores it: no `model`) the row deploy would
    have written for this manifest `entry` (`_build_schedule_create`)?"""
    try:
        wanted = _build_schedule_create(entry)
    except Exception:  # noqa: BLE001 — the preview already failed on this entry
        return True
    return (wanted.cron_expression, wanted.message, wanted.enabled, wanted.timezone,
            wanted.description, wanted.model) == (
        row["cron"], row["message"], row["enabled"], row["timezone"], row["description"], None)


def _template_schedule_collision_warnings(
    agent_names: Dict[str, str], agents_config: Dict[str, SystemAgentConfig],
    template_schedules: Dict[str, Optional[List[dict]]],
) -> List[str]:
    """trinity-enterprise#984: create's dry run names what `create_schedules`
    will skip. The writer skips a manifest schedule whose name the template
    already materialized (ent#89), so the template's row (and its `enabled`)
    is what runs. One line per member whose entry differs from the template's
    row of that name; none otherwise, so a preview without one is
    byte-identical. `template_schedules` is the preflight's read, per short
    name: None (`github:`, not probed, or a template already in `failed[]`)
    adds nothing."""
    warnings: List[str] = []
    for short_name, final_name in agent_names.items():
        config = agents_config[short_name]
        template_rows = template_schedules.get(short_name)
        if not config.schedules or not template_rows:
            continue
        by_name = {row["name"]: row for row in template_rows}
        kept = []
        for entry in config.schedules:
            entry_name = entry.get("name") if isinstance(entry, dict) else None
            if (isinstance(entry_name, str) and entry_name in by_name and entry_name not in kept
                    and not _template_row_equals_entry(by_name[entry_name], entry)):
                kept.append(entry_name)
        if kept:
            listed = ", ".join(
                f"'{n}' (enabled: {str(by_name[n]['enabled']).lower()})" for n in kept)
            warnings.append(
                f"'{final_name}': template '{config.template}' declares schedule(s) {listed}, so "
                f"deploy keeps the template's row and skips the manifest's fields for "
                f"{'it' if len(kept) == 1 else 'them'}.")
    return warnings


async def deploy_manifest(
    manifest_yaml: str,
    current_user: User,
    request: Optional[Request] = None,
    *,
    dry_run: bool = False,
    strict: bool = False,
    create_agent_fn: Optional[Callable] = None,
) -> SystemDeployResponse:
    """
    Deploy a multi-agent system from a YAML manifest.

    This is a "recipe" deployment - agents become independent after creation.

    Best-effort by default (trinity-enterprise#125): a per-agent create failure
    is reported in `failed[]` and the remaining agents still deploy; callers
    must check `status`, not just exceptions. `status` is "deployed" (all
    created), "partial" (some failed), "failed" (none created — RETURNED, not
    raised; the HTTP router maps it to a 500 JSONResponse), or "valid"
    (dry_run). `strict=True` aborts on the first agent-create failure (legacy
    behavior), preserving the failure's original status code by raising
    HTTPException. Parse/validation errors raise HTTPException(400); any other
    unexpected error raises HTTPException(500) — callers see HTTPException
    uniformly (ent#124 verbatim-delta: the catch-all lives here, the
    failed→500 wrap lives in the router).
    """
    try:
        # 1. Parse YAML
        try:
            manifest = parse_manifest(manifest_yaml)
        except ManifestError as e:
            # #1884: a NAMED 400. The refusal must be distinguishable from a
            # generic parse error — "manifest_alias_budget_exceeded" tells an
            # operator what to change; a bare stack trace or a timeout does not.
            raise HTTPException(status_code=400, detail=f"{e.code}: {e}")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 2. Validate manifest
        try:
            validation_warnings = validate_manifest(manifest)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 3. Resolve agent names (handle conflicts)
        # trinity-enterprise#1030 CP5: a `deploy: false` member is skipped and
        # listed, never created; every later phase reads `agent_names`.
        declared_only = [_member_name(manifest.name, s, manifest.naming)
                         for s, c in manifest.agents.items() if not c.deploy]
        agent_names, name_warnings = resolve_agent_names(
            manifest.name,
            {s: c for s, c in manifest.agents.items() if c.deploy},
            naming=manifest.naming,
        )
        if not agent_names:
            # #4130: every member is `deploy: false` — a property of the
            # manifest, named before any read (apply reports on them instead).
            raise HTTPException(status_code=400, detail=(
                "nothing_to_deploy: every member is declared-only (deploy: false); deploy "
                "creates nothing. Remove deploy: false from a member, or use apply to "
                "report on them"))
        all_warnings = validation_warnings + name_warnings
        # #4025: decided once, before the preview, so the preview predicts the write.
        # The refusal is reported only when it withholds a change: a prompt that
        # already matches is apply's `unchanged`, not a refusal. That tells a
        # non-admin whether a guessed prompt matches, which apply's verdict already
        # does, and every agent they own receives the prompt anyway.
        may_set_prompt = _caller_passes_admin_gate(current_user)
        prompt_refused = (
            bool(manifest.prompt)
            and not may_set_prompt
            and db.get_setting_value("trinity_prompt") != manifest.prompt
        )
        # trinity-enterprise#591: one validator for the preview and the write.
        from services import template_source_policy
        bound_refused, bound_allowed = template_source_policy.manifest_refusals(
            current_user,
            [(final, short, manifest.agents[short].template) for short, final in agent_names.items()],
        )
        if declared_only:
            # The response contract is pinned (ent#695 AC6), so the skip is
            # listed where every caller already reads: the warnings.
            all_warnings.append(
                f"Not deployed — declared-only (deploy: false): {', '.join(declared_only)}. "
                f"Deploy creates no agent for them and changes nothing they name.")

        # 4. If dry_run, return preview
        if dry_run:
            if prompt_refused:
                all_warnings.append(PROMPT_REQUIRES_ADMIN_WARNING)
            agents_to_create = [
                {
                    "name": final_name,
                    "short_name": short_name,
                    "template": manifest.agents[short_name].template,
                    # trinity-enterprise#1030 CP6: only when the member declares
                    # one of the new groups, so every other preview is byte-identical.
                    **_configured_preview(manifest.agents[short_name]),
                }
                for short_name, final_name in agent_names.items()
            ]

            # #1841: a preview that only checks manifest SHAPE clears manifests
            # the real deploy then 404s on — a typo'd or renamed template id is
            # the cheapest mistake to make and precisely what a preview is for.
            # It matters more than it sounds: a partial deploy is expensive to
            # undo, because re-running the same manifest creates suffixed
            # duplicates of whatever already succeeded, so recovery is manual
            # and per-agent.
            preflights = {
                short_name: _preflight_template(
                    final_name,
                    short_name,
                    manifest.agents[short_name].template,
                    manifest.agents[short_name].resources,
                )
                for short_name, final_name in agent_names.items()
            }
            preview_failed = [
                failure for failure, _schedules in preflights.values() if failure is not None
            ]
            # #4889 ruling 3: the name, through the classifier create itself
            # refuses on — a preview never says `valid` for a name the run
            # refuses (a renamed agent's former name, a deleted agent the
            # caller cannot manage), and says when it reuses a deleted one.
            all_warnings.extend(await _preview_member_names(agent_names, manifest, current_user,
                                                            preview_failed))
            # trinity-enterprise#591: exactly the members the write refuses.
            preview_failed.extend(
                SystemDeployFailure(name=final, short_name=short, template=template or "",
                                    reason=refusal.message, status_code=403)
                for final, short, template, refusal in bound_refused
            )

            # ent#126 (AC #2): the preview must show permission topology and
            # schedules, not just agent names. Both come from the pure resolvers
            # the real writers consume, so what is previewed is what deploys.
            #
            # `permission_edges` collapses the resolver's ordered write-set to
            # {source: targets} for display. Lossless for the set of writes —
            # each branch writes any given agent at most once (explicit's clear
            # and set phases are disjoint) — and write order carries no meaning
            # for a reader.
            #
            # Topology is OPTIMISTIC: it is resolved against the full agent map,
            # whereas a partial deploy configures permissions against
            # `created_map` (a subset). The UI states this.
            edges, _preview_permission_count = resolve_permission_edges(
                agent_names, manifest.permissions
            )
            try:
                schedules_preview = resolve_schedule_previews(
                    agent_names, manifest.agents
                )
            except Exception as e:  # noqa: BLE001
                # A schedule the writer could not construct (e.g. a field
                # ScheduleCreate rejects). Surfacing it as a preview BLOCKER is
                # the point: post-deploy it degrades to a warning once the fleet
                # already exists (deploy step 9).
                reason, status_code = _failure_reason(e)
                schedules_preview = []
                preview_failed.append(SystemDeployFailure(
                    name=manifest.name,
                    short_name="(schedules)",
                    template="",
                    reason=f"Invalid schedule definition: {reason}",
                    status_code=status_code,
                ))

            # trinity-enterprise#984: a manifest schedule the template already
            # declares is skipped at deploy; say so before it runs.
            all_warnings.extend(_template_schedule_collision_warnings(
                agent_names, manifest.agents,
                {short: schedules for short, (_f, schedules) in preflights.items()}))

            # trinity-enterprise#1030 CP2: the preview already says which grants
            # this caller's credential cannot write.
            from services.system_apply import grants as apply_grants
            held_back = apply_grants.deploy_hold_back_warning(
                agent_names, manifest.agents, current_user)
            if held_back:
                all_warnings.append(held_back)
            from services.system_apply import gates as apply_gates
            gates_held_back = apply_gates.deploy_hold_back_warning(
                agent_names, manifest.agents, current_user)
            if gates_held_back:
                all_warnings.append(gates_held_back)
            else:
                # ent#753: the refusal the write would give, named before it runs.
                all_warnings.extend(apply_gates.preview_warnings(agent_names, manifest.agents))
            from services.system_apply import seats as apply_seats
            seats_held_back = apply_seats.deploy_hold_back_warning(
                agent_names, manifest.agents, current_user)
            if seats_held_back:
                all_warnings.append(seats_held_back)
            # trinity-enterprise#1512: declared run limits this caller's create
            # will not write.
            from services.system_apply import run_limits as apply_run_limits
            limits_held_back = apply_run_limits.deploy_hold_back_warning(
                agent_names, manifest.agents, current_user)
            if limits_held_back:
                all_warnings.append(limits_held_back)
            limits_raised = apply_run_limits.deploy_raised_warning(agent_names, manifest.agents)
            if limits_raised:
                all_warnings.append(limits_raised)

            return SystemDeployResponse(
                # "valid" keeps its meaning — a manifest that will deploy. A
                # preview that found blockers reports `invalid`, matching the
                # deploy path's own vocabulary (`partial` / `failed`) instead of
                # claiming success next to a populated failure list.
                status="invalid" if preview_failed else "valid",
                system_name=manifest.name,
                agents_created=[],
                agents_to_create=agents_to_create,
                agents_declared_only=declared_only,
                prompt_updated=bool(manifest.prompt) and may_set_prompt,
                warnings=all_warnings,
                failed=preview_failed,
                permission_edges=dict(edges),
                schedules_preview=schedules_preview,
                system_view_requested=bool(manifest.system_view),
                # `permissions_configured` / `schedules_created` deliberately stay
                # at their 0 defaults on this branch: they mean "written", and
                # changing a shipped field's meaning would mislead any existing
                # consumer. Callers count the new arrays instead.
            )

        # trinity-enterprise#591: a refused member refuses the whole deploy,
        # before anything is created (ruled 2026-11-06), naming every one.
        if bound_refused:
            await template_source_policy.audit_refusal(
                request, current_user, code=template_source_policy.CODE_SOURCE,
                members=[short for _, short, _, _ in bound_refused],
            )
            raise HTTPException(status_code=403, detail={
                "code": template_source_policy.CODE_SOURCE,
                "message": template_source_policy.manifest_message(bound_refused),
                "members": [{"name": final, "short_name": short, "template": refusal.source}
                            for final, short, _, refusal in bound_refused],
                "allowed_sources": bound_allowed,
                **({"list_unreadable": True} if bound_refused[0][3].list_unreadable else {}),
            })

        # 5. Create all agents — best-effort by default (trinity-enterprise#125):
        # a per-agent failure is collected and the remaining agents still
        # deploy. `strict=True` restores abort-on-first-error, preserving the
        # failing agent's original status code. Each failed create self-cleans
        # via create_agent_internal's own rollback (#1484 _RollbackHandles).
        create_agent = create_agent_fn or _default_create_agent_fn()
        created_agents = []
        failed: list[SystemDeployFailure] = []
        for short_name, config in manifest.agents.items():
            if short_name not in agent_names:  # declared-only (CP5)
                continue
            final_name = agent_names[short_name]

            try:
                # Build AgentConfig for existing create_agent logic
                agent_config = AgentConfig(
                    name=final_name,
                    template=config.template,
                    # #2373: the ADMIN-CONFIGURABLE default, same resolver the
                    # preflight validates against. This was hardcoded
                    # `{"cpu": "2", "memory": "4g"}`, so preview validated one
                    # value and deploy created another the moment an admin moved
                    # the fleet default through
                    # `PUT /api/settings/agent-defaults/resources` — the one spot
                    # that escaped ent#126's pure-resolver no-drift pattern.
                    resources=config.resources or _manifest_default_resources(),
                    # trinity-enterprise#704: a composed fleet declares per member
                    # whether it is an agent or a deployment of a codebase.
                    kind=config.kind,
                    # trinity-enterprise#1383: the member's runtime, when declared.
                    runtime=config.runtime,
                    runtime_model=config.runtime_model,
                    run_limits=config.run_limits,  # trinity-enterprise#1512
                )

                # Create agent using existing internal function
                await create_agent(
                    config=agent_config,
                    current_user=current_user,
                    request=request,
                    skip_name_sanitization=True  # Name already validated
                )

                created_agents.append(final_name)
                logger.info(f"Created agent '{final_name}' for system '{manifest.name}'")

            except Exception as e:
                reason, status_code = _failure_reason(e)
                logger.error(f"Failed to create agent '{final_name}': {reason}")

                if strict:
                    raise HTTPException(
                        status_code=status_code or 500,
                        detail={
                            "error": "Deployment failed",
                            "failed_at": final_name,
                            "created": created_agents,
                            "reason": reason
                        }
                    )

                failed.append(SystemDeployFailure(
                    name=final_name,
                    short_name=short_name,
                    template=config.template,
                    reason=reason,
                    status_code=status_code
                ))

        # 6. Total failure: nothing was created — return the full report; the
        # HTTP router wraps it in a non-2xx response so code-only callers
        # (curl -f) don't read it as success.
        if not created_agents:
            logger.error(
                f"System '{manifest.name}' deploy failed: 0/{len(agent_names)} agents created"
            )
            return SystemDeployResponse(
                status="failed",
                system_name=manifest.name,
                agents_created=[],
                agents_declared_only=declared_only,
                prompt_updated=False,
                warnings=all_warnings,
                failed=failed
            )

        # 6b. Update trinity_prompt (if provided) — moved after the create loop
        # (trinity-enterprise#125) so a totally-failed deploy never mutates the
        # platform-wide prompt; injection happens at agent start (step 12).
        # #4025: only for a caller the settings route's admin gate admits.
        prompt_updated = False
        if manifest.prompt and may_set_prompt:
            db.set_setting("trinity_prompt", manifest.prompt)
            prompt_updated = True
            logger.info(f"Updated trinity_prompt for system '{manifest.name}'")
        elif prompt_refused:
            all_warnings.append(PROMPT_REQUIRES_ADMIN_WARNING)
            logger.warning(
                f"Not applying the prompt of system '{manifest.name}': "
                f"'{current_user.username}' is not an admin (#4025)"
            )

        # 6c. Scope post-create configuration to the agents that were actually
        # created (the config functions skip short_names missing from the map).
        created_set = set(created_agents)
        created_map = {s: f for s, f in agent_names.items() if f in created_set}

        if failed:
            failed_names = [f.name for f in failed]
            all_warnings.append(
                f"Partial deploy: {len(failed)} agent(s) failed to create: {failed_names}. "
                "Re-deploying this manifest will create suffixed duplicates of the "
                "already-created agents — fix the cause and create the missing agents "
                "individually."
            )
            # An orchestrator-workers system without its orchestrator is a
            # headless fleet: survivors keep zero inter-agent permissions.
            if (
                manifest.permissions
                and manifest.permissions.preset == "orchestrator-workers"
                and "orchestrator" in agent_names
                and agent_names["orchestrator"] not in created_set
            ):
                all_warnings.append(
                    "Orchestrator agent failed to create; the deployed workers have "
                    "no inter-agent permissions — the system may be non-functional."
                )

        # 7–11. Post-create configuration — each phase is best-effort
        # (trinity-enterprise#125): once agents exist, a config failure must
        # degrade to a warning, never abort the report the caller was promised.

        # 7. Configure shared folders (Phase 2)
        folders_configured = 0
        try:
            folders_configured = configure_folders(
                agent_names=created_map,
                agents_config=manifest.agents
            )
            logger.info(f"Configured {folders_configured} folder configs for system '{manifest.name}'")
        except Exception as e:
            reason, _ = _failure_reason(e)
            logger.exception(f"Folder configuration failed for system '{manifest.name}'")
            all_warnings.append(f"Failed to configure shared folders: {reason}")

        # 8. Configure permissions (Phase 2)
        permissions_count = 0
        if manifest.permissions:
            try:
                permissions_count = await configure_permissions(
                    agent_names=created_map,
                    permissions=manifest.permissions,
                    created_by=current_user.username
                )
                logger.info(f"Configured {permissions_count} permissions for system '{manifest.name}'")
            except Exception as e:
                reason, _ = _failure_reason(e)
                logger.exception(f"Permission configuration failed for system '{manifest.name}'")
                all_warnings.append(f"Failed to configure permissions: {reason}")

        # 9. Create schedules (Phase 2)
        schedules_count = 0
        try:
            schedules_count = create_schedules(
                agent_names=created_map,
                agents_config=manifest.agents,
                owner_username=current_user.username
            )
            logger.info(f"Created {schedules_count} schedules for system '{manifest.name}'")
        except Exception as e:
            reason, _ = _failure_reason(e)
            logger.exception(f"Schedule creation failed for system '{manifest.name}'")
            all_warnings.append(f"Failed to create schedules: {reason}")

        # 10. Configure tags (ORG-001 Phase 4)
        tags_count = 0
        try:
            tags_count = configure_tags(
                system_name=manifest.name,
                agent_names=created_map,
                agents_config=manifest.agents,
                default_tags=manifest.default_tags
            )
            logger.info(f"Configured {tags_count} tags for system '{manifest.name}'")
        except Exception as e:
            reason, _ = _failure_reason(e)
            logger.exception(f"Tag configuration failed for system '{manifest.name}'")
            all_warnings.append(f"Failed to configure tags: {reason}")

        # The two phases below judge skills.manage themselves, with no fence to
        # record it: one `capability_used` per member the grant decides for
        # (trinity-enterprise#871). A caller without it writes none and is told.
        from db.capability_grants import CAPABILITY_SKILLS_MANAGE
        from dependencies import record_capability_use
        for short, cfg in manifest.agents.items():
            if short in created_map and (cfg.gates or cfg.skills or cfg.skill_sets):
                await record_capability_use(request, current_user, CAPABILITY_SKILLS_MANAGE,
                                            target=created_map[short])

        # 10a. The approval map (trinity-enterprise#1030 CP3), BEFORE the
        # skills: a gate is in place before the skill it governs is delivered
        # (ent#753). Written only by a caller holding skills.manage (T8);
        # otherwise listed as held back. Best-effort, like 7-10.
        gates_unlanded: set = set()
        if any(cfg.gates for cfg in manifest.agents.values()):
            from services.system_apply import gates as apply_gates
            gates_unlanded = apply_gates.declared_keys(created_map, manifest.agents)
            try:
                all_warnings.extend(await apply_gates.deploy(
                    created_map, manifest.agents, current_user, request,
                    unlanded=gates_unlanded))
            except Exception as e:
                reason, _ = _failure_reason(e)
                logger.exception(f"Gate phase failed for system '{manifest.name}'")
                all_warnings.append(f"Failed to write gates: {reason}")

        # 10b. Skills and skill sets (trinity-enterprise#1030), after the tags
        # and before the starts, so a created member's first start delivers
        # them. Best-effort, like 7-10.
        if any(cfg.skills or cfg.skill_sets for cfg in manifest.agents.values()):
            try:
                all_warnings.extend(await assign_manifest_skills(
                    created_map, manifest.agents, current_user,
                    gates_unlanded=gates_unlanded))
            except Exception as e:
                reason, _ = _failure_reason(e)
                logger.exception(f"Skill assignment failed for system '{manifest.name}'")
                all_warnings.append(f"Failed to assign skills: {reason}")

        # 10c. Admin grants (trinity-enterprise#1030 CP2): written only for an
        # admin in a signed-in session — `deploy_system` is agent-callable
        # through `agents.manage`, so any other caller is told what was held
        # back. Best-effort, like 7-10b.
        if any(cfg.grants for cfg in manifest.agents.values()):
            from services.system_apply import grants as apply_grants
            try:
                all_warnings.extend(await apply_grants.deploy(
                    created_map, manifest.agents, current_user, request))
            except Exception as e:
                reason, _ = _failure_reason(e)
                logger.exception(f"Grant phase failed for system '{manifest.name}'")
                all_warnings.append(f"Failed to write grants: {reason}")

        # 10c'. trinity-enterprise#1512: run limits the create held back for
        # this caller (`create_agent_internal` logs it; the deploy says it).
        if any(cfg.run_limits for cfg in manifest.agents.values()):
            from services.system_apply import run_limits as apply_run_limits
            limits_held_back = apply_run_limits.deploy_hold_back_warning(
                created_map, manifest.agents, current_user)
            if limits_held_back:
                all_warnings.append(limits_held_back)
            limits_raised = apply_run_limits.deploy_raised_warning(created_map, manifest.agents)
            if limits_raised:
                all_warnings.append(limits_raised)

        # 10d. The seat each created member holds (trinity-enterprise#1030
        # CP4), through the assignment module's optional writer only, and —
        # like 10c — only for an admin in a signed-in session; otherwise every
        # declared seat is listed as held back. Person seats are never filled.
        # Best-effort, like 7-10c.
        if any(cfg.seat is not None for cfg in manifest.agents.values()):
            from services.system_apply import seats as apply_seats
            try:
                all_warnings.extend(apply_seats.deploy(created_map, manifest.agents, current_user))
            except Exception as e:
                reason, _ = _failure_reason(e)
                logger.exception(f"Seat phase failed for system '{manifest.name}'")
                all_warnings.append(f"Failed to write seats: {reason}")

        # 11. Create System View (ORG-001 Phase 4, optional)
        # create_system_view self-guards (returns None on error).
        system_view_id = None
        if manifest.system_view:
            system_view_id = create_system_view(
                system_name=manifest.name,
                system_view=manifest.system_view,
                default_tags=manifest.default_tags,
                owner_id=str(current_user.id)
            )
            if system_view_id:
                logger.info(f"Created System View '{manifest.system_view.name}' (ID: {system_view_id}) for system '{manifest.name}'")
            else:
                # ent#126: create_system_view swallows its exception and returns
                # None, so without this the only trace of a lost view was a log
                # line — the response looked identical to "no view requested"
                # and a caller would navigate to an unfiltered dashboard.
                all_warnings.append(
                    f"System View '{manifest.system_view.name}' was requested but "
                    "could not be created; the agents are still tagged with the "
                    "system name."
                )

        # 12. Start all agents (triggers Trinity injection with updated prompt)
        start_results = await start_all_agents(created_agents)
        agents_started = sum(1 for status in start_results.values() if status == "started")
        agents_failed = len(created_agents) - agents_started

        if agents_failed > 0:
            failed_agents = [name for name, status in start_results.items() if status != "started"]
            all_warnings.append(f"Failed to start {agents_failed} agents: {failed_agents}")

        logger.info(f"Started {agents_started}/{len(created_agents)} agents for system '{manifest.name}'")

        return SystemDeployResponse(
            status="partial" if failed else "deployed",
            system_name=manifest.name,
            agents_created=created_agents,
            agents_declared_only=declared_only,
            prompt_updated=prompt_updated,
            permissions_configured=permissions_count,
            schedules_created=schedules_count,
            tags_configured=tags_count,
            system_view_created=system_view_id,
            system_view_requested=bool(manifest.system_view),
            warnings=all_warnings,
            failed=failed
        )

    except HTTPException:
        raise
    except Exception as e:
        # #4284: the class name in the body, the scrubbed traceback in the log.
        # Git/GitHub errors can embed a PAT-bearing remote URL (learnings
        # 2026-07-14), so `exc_info=True` would write it raw.
        logger.error("System deployment failed: %s", masked_traceback(e))
        raise HTTPException(
            status_code=500,
            detail=f"Deployment failed ({e.__class__.__name__} — details in backend logs)",
        )


# ============================================================================
# Apply mode (trinity-enterprise#695): reconcile a live system to its manifest.
#
# `deploy_manifest` above is CREATE mode and stays exactly as it is (AC6): it
# can only create, so re-sending a manifest whose agents exist builds `_N`
# copies. Apply is the sibling verb (`POST /api/systems/apply`): per declared
# member, absent -> create, present -> update the declared fields in place,
# present but undeclared -> report as drift. Four parts, in this order:
#
#   read_apply_snapshot   reads only; a failed read is a retryable blocker,
#                         never an empty value (create fails OPEN, apply CLOSED)
#   resolve_apply_plan    pure; per-member verdicts and the ordered write-set
#   execute_apply_plan    writes only, each outcome from the writer's return
#   apply_manifest        snapshot + plan -> refuse, or lock -> re-snapshot +
#                         re-plan under the lock -> execute under a lease keeper
#
# Requirement: docs/memory/requirements/roadmap.md §16.5.4.
# ============================================================================

# Blocker codes. The first five are RETRYABLE: nothing about the manifest is
# wrong, a read or the lock failed (the router answers 503 when only these
# are present, 409 otherwise).
APPLY_RETRYABLE_BLOCKERS = frozenset({
    "membership_tags_unreadable",
    "roster_unreadable",
    "member_reads_unavailable",
    "apply_in_progress",
    "apply_lock_unavailable",
})

# One detail for EVERY declared name the caller may not manage (another user's
# agent, a shared-with-me agent, a soft-deleted name, a reserved volume base,
# a container nobody owns). Byte-identical apart from the name, which the
# caller supplied, so the code and the text never say which of those it is
# (Invariant #8). It adds no existence oracle: `POST /api/agents` already
# answers 409 to any creator for a name that is taken, soft-deleted or
# volume-reserved (`crud._check_name_availability`), and create mode's dry
# run warns `_2` for a live one.
_NAME_UNAVAILABLE_DETAIL = (
    "The agent name '{name}' is in use or reserved by an agent you cannot manage."
)
_NAME_UNAVAILABLE_REMEDY = (
    "Rename this member in the manifest, or have the agent's owner or an admin "
    "run apply."
)


def _apply_blocker(
    code: str, member: Optional[str], detail: str, remedy: str
) -> "SystemApplyBlocker":
    return SystemApplyBlocker(
        code=code,
        member=member,
        detail=detail,
        remedy=remedy,
        retryable=code in APPLY_RETRYABLE_BLOCKERS,
    )


def _read_error(exc: Exception) -> str:
    """What a caller is told about a failed READ: the exception class only.
    A database error's message carries the SQL text and its parameters, which
    belong in the server log, not in an API response."""
    logger.warning("system apply: read failed (%s): %s", type(exc).__name__, exc)
    return type(exc).__name__


def _read_failed(member: Optional[str], what: str, exc: Optional[Exception] = None) -> "SystemApplyBlocker":
    """A read apply depends on failed: retryable, never "absent" (P-B)."""
    reason = f" ({_read_error(exc)})" if exc is not None else ""
    return _apply_blocker(
        "member_reads_unavailable",
        member,
        f"Could not read {what}{reason}.",
        "Retry; apply never treats an unreadable value as absent.",
    )


@dataclass
class ApplyMemberState:
    """What the snapshot knows about one DECLARED member.

    `status` is `absent` (the name is free: create it), `unavailable` (taken
    by something the caller may not manage: the uniform refusal) or `managed`
    (a live agent the caller may manage: reconcile it). The per-member reads
    are populated only for a `managed` member that passed every gate.
    """

    short_name: str
    name: str
    status: str = "absent"
    owner_username: Optional[str] = None
    labels: Optional[Dict[str, str]] = None
    tags: List[str] = field(default_factory=list)
    edges: List[str] = field(default_factory=list)
    schedules: List = field(default_factory=list)
    folders: Optional[object] = None  # db_models.SharedFolderConfig, or None
    resource_limits: Optional[Dict[str, Optional[str]]] = None
    restart_pending: bool = False
    blocked: bool = False
    # trinity-enterprise#1030: a `naming: bare` member that is live and
    # manageable but carries no system tag. Adopted by the plan (one additive
    # tag write), never refused as claimed: that inference is prefix-based and
    # does not exist for a bare name.
    untagged: bool = False
    # trinity-enterprise#1030: individually assigned skills and held sets,
    # read only when the member declares `skills:` / `skill_sets:`.
    skills: List[str] = field(default_factory=list)
    skill_sets: List[str] = field(default_factory=list)
    # trinity-enterprise#1030 CP2: held capabilities, read only when the
    # member declares `grants:`.
    grants: List[str] = field(default_factory=list)
    # trinity-enterprise#1030 CP3: every stored gate row by skill key
    # (tombstones included), read only when the member declares `gates:`.
    gates: Dict[str, dict] = field(default_factory=dict)
    # trinity-enterprise#1043: every skill the member holds (casefolded; set-
    # derived included), read with the gates, so the plan knows which declared
    # gate sits on a skill that keeps running if its write fails.
    skill_names: Set[str] = field(default_factory=set)
    # trinity-enterprise#1068: the held skills an assigned set names
    # (casefolded) — an unassign cannot take one without its siblings, so a
    # failed gate on it stays report-only (`skill_held_via_set`).
    skill_via_sets: Set[str] = field(default_factory=set)
    # trinity-enterprise#1030 CP4: the seat the member holds (None = not
    # observed on this install) and each declared person seat's status.
    seat: Optional[Dict[str, object]] = None
    person_seats: Dict[Tuple[str, str], str] = field(default_factory=dict)
    # trinity-enterprise#1174: the hub member's seat (`seats.read_member_seat`),
    # read for a member to create as well; None when not declared.
    member_seat: Optional[str] = None
    # trinity-enterprise#1030 CP5: a `deploy: false` member. Only two facts
    # are read: whether its name is live, and whether its template is one the
    # catalog offers. Nothing else is read, gated or written.
    declared_only: bool = False
    live: bool = False
    template_in_catalog: Optional[bool] = None
    # #4131: the declared-only name is an agent on the caller's roster that
    # carries the system tag, so restart and teardown reach it.
    tagged_by_system: bool = False
    # #4131: an untagged roster agent holding the name is a member by the
    # `<system>-` prefix alone (prefixed mode), so restart reaches it by name.
    prefixed_by_system: bool = False
    # trinity-enterprise#984: an `absent` member's template, read once
    # (`_preflight_template`): why it cannot resolve, and the schedules create
    # will materialize (a list for `local:` or no template, None when not
    # probed: `github:`).
    template_failure: Optional[SystemDeployFailure] = None
    template_schedules: Optional[List[dict]] = None
    # #4889: the name is a deleted agent's that the caller takes back on create
    # (`name_claims`); the sentence the plan's warnings carry. None otherwise.
    name_notice: Optional[str] = None
    # trinity#4985: for a `managed` member, which of its declared permission
    # targets the owner bound does not refuse (`_read_owner_bound`); an edge
    # to any other has no effect. None = not read, and the plan then checks
    # nothing.
    owner_usable: Optional[Set[str]] = None
    # trinity-enterprise#1512: the stored guardrails (limits + the record of
    # what was declared), read only when the member declares `run_limits:`.
    run_limits_stored: Optional[dict] = None


@dataclass
class ApplySnapshot:
    """Everything apply read, and every blocker the reads or gates produced."""

    system_name: str
    roster: List[str]
    membership: SystemMembership
    members: Dict[str, ApplyMemberState]
    blockers: List["SystemApplyBlocker"]
    caller_id: int
    caller_username: str
    caller_role: str
    caller_is_admin: bool
    stored_prompt: Optional[str] = None
    # The fleet default a member to create gets when it declares no resources
    # (`_manifest_default_resources`, a settings read): read here so a failure
    # is a blocker, never an exception after the first write.
    default_resources: Optional[Dict[str, str]] = None
    views: List = field(default_factory=list)
    # trinity-enterprise#1030: one library verdict per declared skill / set
    # name (None = assignable), read once for the whole manifest.
    skill_verdicts: Dict = field(default_factory=dict)
    skill_set_verdicts: Dict = field(default_factory=dict)
    # trinity-enterprise#1030 CP2: does the CALLER pass the grant route's gate
    # (`dependencies.is_interactive_admin`)? Decides write vs. held-back report
    # for every `grants:` and `seat:` entry; never a blocker.
    grant_writer: bool = False
    # trinity-enterprise#1174: does the caller pass `dependencies.can_seat_member`
    # (an admin person, key or session)? With `grant_writer` it decides the
    # `holder: member` seat; see `_member_writer`.
    member_writer: bool = False
    # trinity-enterprise#1068: `apply_unassign_on_failed_gate`, read once here
    # so the dry run and the run decide the same consequence.
    unassign_on_failed_gate: bool = True
    # trinity-enterprise#1512: per member name declaring `run_limits:`, does the
    # caller pass the guardrails route's gate on it? Write vs. held-back report.
    run_limits_writers: Dict[str, bool] = field(default_factory=dict)


def _member_container(name: str):
    """The one per-member container read apply makes (a test seam).

    `get_agent_container` turns every Docker error into None, so a caller must
    never read None as "no container" for a name the tri-state roster already
    showed: the snapshot treats it as a read failure.
    """
    from services.docker_service import get_agent_container
    return get_agent_container(name)


def _container_labels(container) -> Optional[Dict[str, str]]:
    if container is None:
        return None
    try:
        labels = (container.attrs or {}).get("Config", {}).get("Labels")
    except Exception:  # noqa: BLE001 — an unreadable container is a read failure
        return None
    return dict(labels) if isinstance(labels, dict) else None


async def _restart_pending(name: str, container) -> bool:
    """Does the stored config differ from what this container runs?

    The platform's OWN start-path drift predicates, so apply's
    `restart_required` cannot disagree with what the next start will do:
    computed every run from the container, never from this run's writes,
    so an override stored by an earlier apply keeps reporting until a restart.
    """
    from services.agent_service.helpers import (
        check_guardrails_env_matches,
        check_resource_limits_match,
        check_shared_folder_mounts_match,
    )
    resources_match = check_resource_limits_match(container, name)
    # strict: a failed source-volume inspect raises (a read failure, P-B)
    # instead of reading as "mounts match".
    folders_match = await check_shared_folder_mounts_match(container, name, strict=True)
    # trinity-enterprise#1512: stored run limits the container does not run
    # yet (the start path's own GUARD-001 predicate).
    guardrails_match = check_guardrails_env_matches(container, name)
    return not (resources_match and folders_match and guardrails_match)


def _evidence_remedy(name: str, system_name: str, declared: bool) -> str:
    if declared:
        return (
            f"Add this system's tag to '{name}' with the additive "
            f"`POST /api/agents/{name}/tags/{system_name}` (or the MCP `tag_agent` "
            f"tool); not `PUT /api/agents/{name}/tags`, which replaces the whole set."
        )
    return (
        f"If '{name}' belongs to '{system_name}', add the tag '{system_name}' "
        f"(`POST /api/agents/{name}/tags/{system_name}`). If it belongs to another "
        f"system (e.g. '{system_name}-extra'), tag it with THAT system's name, "
        f"which takes it out of this one. Or rename it."
    )


def _template_in_catalog(template: str) -> bool:
    """trinity-enterprise#1030 CP5: is a declared-only member's template one
    the catalog offers? `github:` asks the catalog (#3545); `local:` asks the
    one resolver create mode uses (curated root, then the deploy-local store),
    so "in the catalog" means "a deploy would find it". Raises on a failed
    read; an id the resolver refuses is not in the catalog."""
    from services import template_service
    if template.startswith("github:"):
        return template_service.is_catalog_github_template(template[len("github:"):])
    from services.agent_service import crud
    try:
        path = crud._resolve_local_template_dir(template[len("local:"):])
    except HTTPException:
        return False
    return (path / "template.yaml").exists()


def _owner_is_admin(username: str) -> bool:
    """Is `username` an admin? Fails closed (a read error is no)."""
    try:
        user = db.get_user_by_username(username)
    except Exception:  # noqa: BLE001
        logger.warning("system apply: could not read the role of %s; treating as not admin", username)
        return False
    return bool(user) and user.get("role") == "admin"


def _read_owner_bound(manifest: SystemManifest, snapshot: ApplySnapshot,
                      declared: Dict[str, str]) -> None:
    """For each managed member, which of the targets the manifest gives it its
    owner can open (trinity#4985): an edge S -> T has an effect only while S's
    owner can open T (trinity#4577, `db.owner_usable_targets`, which fails
    closed). A target apply will CREATE does not exist yet, so the helper would
    say no; it is predicted instead: create makes the caller its owner, so S's
    owner can open it exactly when that owner is the caller or an admin. An
    edge FROM a member to create always passes (its owner, the caller, manages
    every declared existing member), so only managed members are read.

    Only targets that are agents the caller manages, or members to create,
    are judged. Any other target (a name held by an agent the caller cannot
    manage, a bare container, a reserved name) already refuses the run as
    `member_name_unavailable`; saying what its owner can open would be a
    claim about something the caller cannot see, or that is not an agent.
    """
    desired = _desired_edges(
        {s: n for s, n in declared.items() if manifest.agents[s].deploy}, manifest.permissions)
    by_name = {st.name: st for st in snapshot.members.values()}
    for state in snapshot.members.values():
        if state.status != "managed" or state.blocked:
            continue
        owner = state.owner_username
        targets = desired.get(state.name, [])
        created = [t for t in targets if t in by_name and by_name[t].status == "absent"]
        existing = [t for t in targets if t in by_name and by_name[t].status == "managed"]
        usable: Set[str] = {t for t in targets if t not in created and t not in existing}
        if owner and existing:
            usable |= set(db.owner_usable_targets(state.name, existing, owner_username=owner))
        if owner and created and (owner == snapshot.caller_username or _owner_is_admin(owner)):
            usable |= set(created)
        state.owner_usable = usable


async def read_apply_snapshot(manifest: SystemManifest, current_user: User) -> ApplySnapshot:
    """Read what apply needs to plan. Reads only, never writes (AC4).

    Roster: the live ownership rows (a recovered agent with no container
    included) the caller may manage, by the name classification's predicate (a live owner +
    `can_user_share_agent` + `agent_may_reach(manage=True)`): an agent merely
    shared with the caller, or a container nobody owns, is outside it, so it
    never blocks the run or shows as drift. The tri-state container list is
    still read (an unreadable Docker refuses) — never
    `get_accessible_agents`, which is built on `list_all_agents_fast` and
    returns `[]` without a Docker client, so the evidence gate would pass over
    an empty membership (#2196 class). The ownership rows bring in a recovered
    agent with no container.

    Each declared name is classified GLOBALLY, never from the caller's roster:
    taken (a container, the #1790 predicate, or a reserved volume base)
    AND a live agent the caller may manage (the deploy-local predicate,
    `can_user_share_agent` + `agent_may_reach(manage=True)`) -> the specific
    gates, then reconcile; taken but not manageable -> one uniform
    `member_name_unavailable`; free -> create. Never "absent -> create" for a
    taken name, so apply cannot suffix.
    """
    from dependencies import agent_may_reach, can_seat_member, is_interactive_admin

    from services import docker_service
    from services.agent_service import crud
    from services.agent_service.crud import agent_name_is_taken

    system = manifest.name
    blockers: List[SystemApplyBlocker] = []

    caller_is_admin = _caller_passes_admin_gate(current_user)

    snapshot = ApplySnapshot(
        system_name=system,
        roster=[],
        membership=SystemMembership(members=[]),
        members={},
        blockers=blockers,
        caller_id=current_user.id,
        caller_username=current_user.username,
        caller_role=current_user.role,
        caller_is_admin=caller_is_admin,
        grant_writer=is_interactive_admin(current_user),
        member_writer=can_seat_member(current_user),
    )

    # 1. Roster (see the docstring).
    states = docker_service.agent_container_states()
    roster_ok = docker_ok = states is not None
    if states is None:
        blockers.append(_apply_blocker(
            "roster_unreadable", None,
            "Docker could not be asked which agent containers exist.",
            "Retry when Docker is reachable. An unreadable Docker would read as "
            "'no members, no drift', so apply refuses instead.",
        ))
        states = {}
    try:
        live_rows = set(db.get_all_agent_metadata().keys())
    except Exception as e:  # noqa: BLE001 — fail closed (P-B)
        roster_ok = False
        live_rows = set()
        blockers.append(_apply_blocker(
            "roster_unreadable", None,
            f"Could not read the agent ownership rows ({_read_error(e)}).",
            "Retry; apply never plans over a roster it could not read.",
        ))
    if roster_ok:
        try:
            # A live owner row first (`bool(owner)`): an admin
            # passes `can_user_share_agent` for ANY name, so a container with no
            # live owner row (nobody's to manage; its tag route 404s) would
            # otherwise refuse an admin's run or show as drift.
            snapshot.roster = [
                n for n in sorted(live_rows)
                if db.can_user_share_agent(current_user.username, n)
                and agent_may_reach(current_user, n, manage=True)
            ]
        except Exception as e:  # noqa: BLE001
            roster_ok = False
            blockers.append(_apply_blocker(
                "roster_unreadable", None,
                f"Could not check access to the agents ({_read_error(e)}).",
                "Retry; apply never plans over a roster it could not read.",
            ))

    # 2. Membership through THE one predicate, and the evidence gate (AC5).
    declared = declared_names(manifest)
    if roster_ok:
        snapshot.membership = system_membership(system, snapshot.roster, naming=manifest.naming)
        if not snapshot.membership.tags_readable:
            blockers.append(_apply_blocker(
                "membership_tags_unreadable", None,
                "The agents' tags could not be read, so membership can only be "
                "guessed from names.",
                "Retry; apply refuses on unverified membership rather than guess.",
            ))

    # 3. Each declared name, classified globally.
    for short, name in declared.items():
        state = ApplyMemberState(short_name=short, name=name)
        snapshot.members[short] = state
        try:
            taken = (
                name in states
                or agent_name_is_taken(name)
                or db.is_volume_base_reserved(name)
            )
            # #4889: a taken name with no live agent behind it is a deleted
            # agent's, a renamed agent's former name, or a bare container —
            # classified by the predicate create refuses on, so this plan and
            # the run agree (ruling 3) and the refusal says why (ruling 2).
            claim = None
            if taken and name not in states and not await asyncio.to_thread(
                    db.get_agent_owner, name):
                from services.agent_service import name_claims
                claim = await name_claims.probe_reuse(await asyncio.to_thread(
                    name_claims.classify_name, name, current_user))
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(name, f"whether '{name}' exists", e))
            state.blocked = True
            continue
        if claim is not None and claim.reusable:
            # Created like a free name; create moves the deleted agent away.
            taken = False
            state.name_notice = f"{name}: {claim.message}"
        elif claim is not None and claim.refused and manifest.agents[short].deploy:
            state.status = "unavailable"
            state.blocked = True
            uniform = claim.code == "name_unavailable"  # ent#695: nothing about whose
            blockers.append(_apply_blocker(
                "member_name_unavailable", name,
                _NAME_UNAVAILABLE_DETAIL.format(name=name) if uniform else claim.reason,
                _NAME_UNAVAILABLE_REMEDY if uniform else claim.remedy))
            continue
        if not manifest.agents[short].deploy:  # trinity-enterprise#1030 CP5
            state.declared_only, state.live = True, bool(taken)
            state.tagged_by_system = bool(  # #4131
                roster_ok and snapshot.membership.tags_readable
                and snapshot.membership.evidence.get(name) in ("tag", "both"))
            state.prefixed_by_system = bool(
                roster_ok and snapshot.membership.tags_readable
                and snapshot.membership.evidence.get(name) == "prefix")
            try:
                state.template_in_catalog = _template_in_catalog(manifest.agents[short].template)
            except Exception as e:  # noqa: BLE001
                blockers.append(_read_failed(name, f"the template catalog for '{name}'", e))
                state.blocked = True
            if not taken and not docker_ok:
                state.blocked = True  # P-B: liveness unknown
            continue
        if not taken:
            if not docker_ok:
                # P-B: with Docker unreadable a name held only by a container
                # reads as free; its verdict is unknown, never `create`.
                state.blocked = True
                continue
            # trinity-enterprise#984: create refuses a leftover volume (#1667)
            # through this same function, so the plan refuses it first instead
            # of planning a `create` that fails with 409. #4889: a reused
            # deleted name's volumes are the deleted agent's, moved to its
            # archive name before create probes — never a leftover.
            try:
                refusal = None if state.name_notice else await crud.create_volume_refusal(name)
            except Exception as e:  # noqa: BLE001 — never "free" (P-B)
                blockers.append(_read_failed(name, f"whether '{name}' has a leftover data volume", e))
                state.blocked = True
                continue
            if refusal is not None:
                blockers.append(_apply_blocker(
                    f"member_{refusal.kind}", name, refusal.detail,
                    f"Remove the volume (docker volume rm {refusal.volume}) or rename "
                    "this member in the manifest. Apply never adopts leftover data."))
                state.blocked = True
                continue
            # trinity-enterprise#984: the template, read once for the plan's
            # preflight and its schedule prediction.
            state.template_failure, state.template_schedules = _preflight_template(
                name, short, manifest.agents[short].template, None)
            try:  # trinity-enterprise#1174: the dry run says whether a member is recorded
                from services.system_apply import seats as apply_seats
                state.member_seat = apply_seats.read_member_seat(name, manifest.agents[short])
            except Exception as e:  # noqa: BLE001
                blockers.append(_read_failed(name, f"the configuration of '{name}'", e))
                state.blocked = True
            continue  # absent -> create

        try:
            owner = db.get_agent_owner(name)
            manageable = bool(owner) and bool(
                db.can_user_share_agent(current_user.username, name)
            ) and agent_may_reach(current_user, name, manage=True)
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(name, f"who manages '{name}'", e))
            state.blocked = True
            continue
        if not manageable:
            state.status = "unavailable"
            state.blocked = True
            blockers.append(_apply_blocker(
                "member_name_unavailable", name,
                _NAME_UNAVAILABLE_DETAIL.format(name=name),
                _NAME_UNAVAILABLE_REMEDY,
            ))
            continue

        # A live agent the caller may manage: only now the specific gates.
        state.status = "managed"
        state.owner_username = owner.get("owner_username")
        try:
            is_system = bool(owner.get("is_system")) or bool(db.is_system_agent(name))
            ephemeral = db.get_agent_ephemeral_info(name)
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(name, f"the kind of agent '{name}' is", e))
            state.blocked = True
            continue
        if ephemeral is None:
            # The name is known to exist; an empty follow-up read is a read
            # failure, not an absence (P-B).
            blockers.append(_read_failed(name, f"the kind of agent '{name}' is"))
            state.blocked = True
            continue
        gate = None
        if is_system:
            gate = ("member_is_system_agent",
                    f"'{name}' is a system agent; apply never reconfigures one.",
                    "Remove it from the manifest.")
        elif ephemeral.get("is_ephemeral"):
            gate = ("member_is_ephemeral",
                    f"'{name}' is an ephemeral agent (budgeted, discarded at its budget).",
                    "Remove it from the manifest, or let it be discarded and re-apply.")
        elif not docker_ok:
            # Docker could not be asked: `roster_unreadable` already refuses
            # the run, and "no container" is unknown here, not absent (P-B,
            # #2196) — never a `member_container_missing` that says otherwise.
            state.blocked = True
            continue
        elif name not in states:
            gate = ("member_container_missing",
                    f"'{name}' has an ownership row but no container.",
                    f"Start '{name}' (its container is rebuilt from the workspace "
                    "volume), then re-apply.")
        elif (roster_ok and snapshot.membership.tags_readable
              and name not in snapshot.membership.members and manifest.naming == "bare"):
            # trinity-enterprise#1030 (T1 = A): `naming: bare` + the declared
            # name + a person's credential is the explicit statement; the plan
            # adopts it. Residual, stated: a bare agent tagged with ANOTHER
            # bare system's name cannot be told apart (no prefix evidence), so
            # the plan SHOWS its tags and membership stays a union.
            state.untagged = True
        elif roster_ok and snapshot.membership.tags_readable and name not in snapshot.membership.members:
            gate = ("member_claimed_by_another_system",
                    f"'{name}' carries another system's tag that claims it.",
                    f"Remove that tag from '{name}' if it belongs to '{system}', or "
                    "rename this member in the manifest.")
        if gate is not None:
            blockers.append(_apply_blocker(gate[0], name, gate[1], gate[2]))
            state.blocked = True
            continue
        if snapshot.membership.evidence.get(name) == "prefix":
            state.blocked = True  # refused below by the evidence gate (AC5)
            continue

        # The member passed every gate: read what the plan compares.
        try:
            state.tags = list(db.get_agent_tags(name) or [])
            state.edges = list(db.get_permitted_agents(name) or [])
            state.schedules = list(db.list_agent_schedules(name) or [])
            state.folders = db.get_shared_folder_config(name)
            state.resource_limits = db.get_resource_limits(name)
            from services.system_apply import skills as apply_skills
            if apply_skills.declares(manifest.agents[state.short_name]):  # trinity-enterprise#1030
                state.skills, state.skill_sets = apply_skills.read_member(name)
            if manifest.agents[state.short_name].grants is not None:  # trinity-enterprise#1030 CP2
                from services.system_apply import grants as apply_grants
                state.grants = apply_grants.read_member(name)
            if manifest.agents[state.short_name].gates is not None:  # trinity-enterprise#1030 CP3
                from services.system_apply import gates as apply_gates
                state.gates = apply_gates.read_member(name)
                state.skill_names = apply_gates.read_held_skills(name)  # trinity-enterprise#1043
                state.skill_via_sets = apply_gates.read_held_via_sets(name)  # trinity-enterprise#1068
            from services.system_apply import seats as apply_seats
            if apply_seats.declares(manifest.agents[state.short_name]):  # trinity-enterprise#1030 CP4
                state.seat, state.person_seats = apply_seats.read_member(
                    name, manifest.agents[state.short_name])
                state.member_seat = apply_seats.read_member_seat(  # trinity-enterprise#1174
                    name, manifest.agents[state.short_name])
            if manifest.agents[state.short_name].run_limits:  # trinity-enterprise#1512
                from services.system_apply import run_limits as apply_run_limits
                state.run_limits_stored = apply_run_limits.read_member(name)
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(name, f"the configuration of '{name}'", e))
            state.blocked = True
            continue
        try:
            container = _member_container(name)
            state.labels = _container_labels(container)
            if state.labels is None:
                blockers.append(_read_failed(name, f"the container of '{name}'"))
                state.blocked = True
                continue
            state.restart_pending = await _restart_pending(name, container)
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(name, f"the container of '{name}'", e))
            state.blocked = True
            continue

    # 3a. trinity#4985: the owner bound on every edge a managed member declares.
    await asyncio.to_thread(_read_owner_bound, manifest, snapshot, declared)

    # The evidence gate, literally (AC5): ANY computed member, declared or
    # not, matched by name only. Before any write, and before the lock.
    if roster_ok and snapshot.membership.tags_readable:
        unavailable = {s.name for s in snapshot.members.values() if s.status == "unavailable"}
        declared_set = set(declared.values())
        # #4131: a `deploy: false` member is never written, so the gate (which
        # protects writes) does not apply, and "add the tag" would make it
        # restart-reachable. Excluded in both naming modes.
        declared_only = {s.name for s in snapshot.members.values() if s.declared_only}
        for member in snapshot.membership.members:
            if (snapshot.membership.evidence.get(member) != "prefix" or member in unavailable
                    or member in declared_only):
                continue
            is_declared = member in declared_set
            blockers.append(_apply_blocker(
                "membership_evidence_prefix_only", member,
                f"'{member}' is matched to '{system}' by its name only; no deploy "
                f"ever tagged it{'' if is_declared else ', and the manifest does not declare it'}.",
                _evidence_remedy(member, system, is_declared),
            ))

    # 3b. trinity-enterprise#1030: the library verdict for every declared
    # skill and set, once for the manifest.
    if any(cfg.skills or cfg.skill_sets for cfg in manifest.agents.values()):
        from services.system_apply import skills as apply_skills
        try:
            snapshot.skill_verdicts, snapshot.skill_set_verdicts = (
                apply_skills.read_library(manifest))
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(None, "the skills library", e))

    # 4. The default resources for members to create that declare none.
    if any(st.status == "absent" and not st.blocked and not manifest.agents[st.short_name].resources
           for st in snapshot.members.values()):
        try:
            snapshot.default_resources = dict(_manifest_default_resources())
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(None, "the default agent resources", e))

    # trinity-enterprise#1512: the guardrails route's gate, per member that
    # declares run limits (a member to create is the caller's own).
    if any(cfg.run_limits for cfg in manifest.agents.values()):
        from services.system_apply import run_limits as apply_run_limits
        for st in snapshot.members.values():
            if manifest.agents[st.short_name].run_limits and not st.blocked:
                snapshot.run_limits_writers[st.name] = apply_run_limits.may_write(
                    current_user, st.name, creating=st.status == "absent")

    # trinity-enterprise#1068: the per-install switch, once per apply.
    if any(cfg.gates for cfg in manifest.agents.values()):
        try:
            from services.settings_service import get_ops_setting
            snapshot.unassign_on_failed_gate = bool(
                get_ops_setting("apply_unassign_on_failed_gate", as_type=bool))
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(None, "the apply_unassign_on_failed_gate setting", e))

    # 5. The platform prompt and the system view (only when the manifest asks).
    if manifest.prompt:
        try:
            setting = db.get_setting("trinity_prompt")
            snapshot.stored_prompt = setting.value if setting is not None else None
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(None, "the platform prompt", e))
    if manifest.system_view:
        try:
            # Own or shared views only: never another user's private view.
            snapshot.views = list(db.list_user_system_views(str(current_user.id)) or [])
        except Exception as e:  # noqa: BLE001
            blockers.append(_read_failed(None, "your system views", e))

    return snapshot


# ----------------------------------------------------------------------------
# Schedule matching: the seam schedule identity (trinity-enterprise#694 /
# trinity#1198) plugs into.
#
# No identity column exists on `agent_schedules` (`db/tables.py`), so the
# default policy matches by exact name, unique on BOTH sides, and fails closed
# otherwise. The policy is a function over the declaration and the candidate
# rows rather than a scalar key, because the id-first search those issues
# describe is two-stage with an extra outcome: declared id -> stored id; no id
# match but the same name -> `unlinked` (reported, never adopted). The writers
# consume ACTIONS, never matches, so that policy replaces this one without
# touching a writer.
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class ScheduleMatch:
    """How one declared schedule relates to the member's live rows."""

    kind: str  # "matched" | "missing" | "unlinked" | "ambiguous"
    row: Optional[object] = None
    rows: Tuple = ()


def schedule_match_policy(declared_entry: dict, live_rows) -> ScheduleMatch:
    """The default policy: exact name, unique on both sides.

    Never produces `unlinked`: with no identity to link by, every row is
    "unlinked", so the #1198 rule read literally ("never adopt an unlinked
    row") would make an in-place update impossible (AC2). Two live rows with
    the declared name are `ambiguous`, which refuses the run.
    """
    same = [r for r in live_rows if getattr(r, "name", None) == declared_entry.get("name")]
    if not same:
        return ScheduleMatch("missing")
    if len(same) > 1:
        return ScheduleMatch("ambiguous", rows=tuple(same))
    return ScheduleMatch("matched", row=same[0])


@dataclass(frozen=True)
class ScheduleAction:
    """What apply does about one declared entry or one live row.

    `create` / `update` are writes; `in_sync` is nothing; `enabled_differs`,
    `undeclared` and `unlinked` are reports; `ambiguous` and `declared_twice`
    are blockers.
    """

    kind: str
    name: str
    entry: Optional[dict] = None
    row: Optional[object] = None
    fields: Dict = field(default_factory=dict)   # update: column -> declared value
    current: Dict = field(default_factory=dict)  # update: column -> live value


# The manifest keys a MATCHED row is compared on, the `Schedule` column each
# maps to, and whether the key is always compared. `timezone` and
# `description` only when the entry declares them: comparing the defaults
# `_build_schedule_create` fills in would reset a row's `Europe/Berlin` to UTC
# and wipe a template's `purpose:` description. `model` likewise (#4151): an
# entry that names no model leaves a row's override alone. `enabled` is
# never compared for a write.
_SCHEDULE_DECLARED_FIELDS = (
    ("cron", "cron_expression", True),
    ("message", "message", True),
    ("timezone", "timezone", False),
    ("description", "description", False),
    ("model", "model", False),
)


def resolve_declared_schedule_actions(
    declared, live, *, match: Callable = schedule_match_policy
) -> List[ScheduleAction]:
    """Diff a member's declared schedules against its live rows (pure).

    * declared, no match -> `create` (through the shared `_build_schedule_create`);
    * matched -> `update` of only the declared fields that differ, or `in_sync`;
      a different `enabled` is reported (`enabled_differs`), never written, so
      apply cannot arm a row a template left off (#1198 §5) nor disarm one an
      operator turned on;
    * a live row no entry names -> `undeclared` (reported, left as it is: a
      declared RENAME is therefore a `create` plus the old row reported, still
      armed as it was, never presented as an update);
    * two live rows with one name -> `ambiguous`; one name declared twice ->
      `declared_twice` (both refuse the run; the writers never guess).
    """
    entries = list(declared or [])
    counts: Dict = {}
    for entry in entries:
        counts[entry.get("name")] = counts.get(entry.get("name"), 0) + 1

    actions: List[ScheduleAction] = []
    named = set()
    twice_reported = set()
    for entry in entries:
        name = entry.get("name")
        named.add(name)
        if counts[name] > 1:
            if name not in twice_reported:
                twice_reported.add(name)
                actions.append(ScheduleAction("declared_twice", name, entry=entry))
            continue
        found = match(entry, live)
        if found.kind == "missing":
            actions.append(ScheduleAction("create", name, entry=entry))
            continue
        if found.kind == "ambiguous":
            actions.append(ScheduleAction("ambiguous", name, entry=entry))
            continue
        if found.kind == "unlinked":
            actions.append(ScheduleAction("unlinked", name, entry=entry, row=found.row))
            continue
        row = found.row
        fields, current = {}, {}
        for key, column, always in _SCHEDULE_DECLARED_FIELDS:
            if not always and key not in entry:
                continue
            if entry.get(key) != getattr(row, column, None):
                fields[column] = entry.get(key)
                current[column] = getattr(row, column, None)
        actions.append(ScheduleAction(
            "update" if fields else "in_sync", name,
            entry=entry, row=row, fields=fields, current=current,
        ))
        # P-F: a schedule the manifest creates is armed unless it says
        # otherwise, so that is what "the manifest wants" means here too.
        wanted = bool(entry.get("enabled", True))
        if wanted != bool(getattr(row, "enabled", False)):
            actions.append(ScheduleAction(
                "enabled_differs", name, entry=entry, row=row,
                fields={"enabled": wanted},
                current={"enabled": bool(getattr(row, "enabled", False))},
            ))

    for row in live:
        if getattr(row, "name", None) not in named:
            actions.append(ScheduleAction("undeclared", row.name, row=row))
    return actions


# ----------------------------------------------------------------------------
# The plan: pure over the manifest and the snapshot (P-D: the dry run and the
# real run compute it with the same functions).
# ----------------------------------------------------------------------------

# Field coverage census. Every `SystemManifest` /
# `SystemAgentConfig` field and every schedule key `_build_schedule_create`
# reads appears here exactly once, so a new manifest key fails CI
# (`test_ent695_apply_engine.py`) until someone decides what apply does with
# it. `inert`: neither mode writes it anywhere.
APPLY_FIELD_CLASSES = frozenset({"reconciled", "report-only", "create-only", "inert"})
APPLY_FIELD_CLASSIFICATION: Dict[str, Tuple[str, str]] = {
    "SystemManifest.name": ("reconciled", "the system tag and every member's name"),
    "SystemManifest.description": ("inert", "neither mode stores it"),
    "SystemManifest.prompt": ("reconciled", "admin only, the same gate as deploy"),
    "SystemManifest.agents": ("reconciled", "absent -> create, present -> update"),
    "SystemManifest.permissions": ("reconciled", "edges added; extras reported, never removed"),
    "SystemManifest.default_tags": ("reconciled", "added, never replaced"),
    "SystemManifest.system_view": ("reconciled", "created when absent; differences reported"),
    "SystemManifest.naming": ("reconciled", "how a short name maps to a member name; prefixed is today"),
    "SystemManifest.unknown_keys": ("report-only", "warnings from validate_manifest"),
    "SystemManifest.unknown_agent_keys": ("report-only", "warnings from validate_manifest"),
    "SystemAgentConfig.template": ("report-only", "template_differs; used to create"),
    "SystemAgentConfig.resources": ("reconciled", "declared keys win as overrides (P-F exception 2)"),
    "SystemAgentConfig.folders": ("reconciled", "declared keys only on an existing member"),
    "SystemAgentConfig.schedules": ("reconciled", "matched by name; see schedule.*"),
    "SystemAgentConfig.tags": ("reconciled", "added, never replaced"),
    "SystemAgentConfig.kind": ("create-only", "nothing readable stores it"),
    "SystemAgentConfig.runtime": ("create-only", "the container's runtime is fixed at create; "
                                  "the template's own runtime block wins over it"),
    "SystemAgentConfig.runtime_model": ("create-only", "the model the container is created with"),
    "SystemAgentConfig.skills": ("reconciled", "library skills assigned when missing; extras reported"),
    "SystemAgentConfig.skill_sets": ("reconciled", "skill sets assigned when missing; extras reported"),
    "SystemAgentConfig.grants": ("reconciled", "capabilities granted when missing, by an admin in a "
                                 "signed-in session only (else grant_requires_interactive_admin); "
                                 "extras reported, never revoked"),
    "SystemAgentConfig.gates": ("reconciled", "explicit skill gates set or rewritten through the "
                                "gate map's own write; undeclared gates reported, never cleared"),
    "SystemAgentConfig.seat": ("reconciled", "the canon seat the agent holds, written only through "
                               "an assignment module's optional writer; unobserved without it"),
    "SystemAgentConfig.credentials": ("report-only", "variable NAMES the member needs; parsed and "
                                                      "previewed, never written (trinity-enterprise#1109)"),
    "SystemAgentConfig.deploy": ("report-only", "false names a member without running it "
                                 "(declared_only): template_in_catalog / template_not_in_catalog / "
                                 "declared_only_member_live reported; never created, reconciled "
                                 "or deleted"),
    "SystemAgentConfig.run_limits": ("reconciled", "written when unset or still the value a "
                                     "template or manifest declared; a limit set by hand is "
                                     "reported (run_limit_set_by_hand), never overwritten; "
                                     "the guardrails route's gate, else run_limits_held_back"),
    "SystemAgentConfig.person_seats": ("report-only", "seats a person must fill, by role and kind, "
                                       "never a person; reported filled / vacant / unobserved, "
                                       "never filled"),
    "schedule.name": ("reconciled", "the match key"),
    "schedule.cron": ("reconciled", "updated in place"),
    "schedule.message": ("reconciled", "updated in place"),
    "schedule.enabled": ("create-only", "never written on a matched row; enabled_differs"),
    "schedule.timezone": ("reconciled", "only when declared"),
    "schedule.description": ("reconciled", "only when declared"),
    "schedule.model": ("reconciled", "only when declared"),
}

# The order the executor writes in, by kind (phase-major, as create mode does),
# and each kind's `failed[].step`: the name the write itself reports, so a
# skipped write and an attempted one never use two names for one writer.
_APPLY_OP_STEP = {
    "tag": "tag", "edge": "permissions", "folders": "folders", "resources": "resources",
    "created_resources": "resources",
    # trinity-enterprise#1512: before any start, so a created member's first
    # start already runs with its declared limits.
    "run_limits": "run_limits",
    "schedule_create": "schedules",
    "schedule_update": "schedules", "created_schedules": "schedules",
    # trinity-enterprise#1030 CP3: the approval map BEFORE the skill phases,
    # so a skill is gated before it is delivered (ent#753).
    "gate_set": "gates",
    # trinity-enterprise#1030: after every other member write (the gates a
    # skill brings are written with it, before delivery), before the starts.
    "skill_assign": "skills", "skill_set_assign": "skill_sets",
    # trinity-enterprise#1030 CP2: a capability after the member's skills, so a
    # created member starts holding what the manifest says it holds.
    "grant": "grants",
    # trinity-enterprise#1030 CP4: the agent's own seat, last, through the
    # assignment module's optional writer.
    "seat_set": "seat",
    # trinity-enterprise#1174: the hub member's primary seat (and the share
    # that shows them the agent), after the agent's own seat.
    "member_seat_set": "person_seats",
}
_APPLY_OP_PHASES = tuple(_APPLY_OP_STEP)


@dataclass
class ApplyOp:
    """One write the executor makes. `member` is the agent it names."""

    kind: str
    member: Optional[str]
    short_name: str
    args: Dict = field(default_factory=dict)


@dataclass
class ApplyMemberPlan:
    name: str
    short_name: str
    verdict: str  # "create" | "update" | "unchanged" | "blocked"
    config: SystemAgentConfig
    creating: bool = False
    changes: List["SystemApplyChange"] = field(default_factory=list)
    ops: List[ApplyOp] = field(default_factory=list)
    restart_required: bool = False
    # trinity-enterprise#1030 CP6: config groups the platform could not observe.
    unobserved: List[str] = field(default_factory=list)


@dataclass
class ApplyPlan:
    system_name: str
    agent_names: Dict[str, str]  # short -> final, the full declared map
    members: Dict[str, ApplyMemberPlan]
    drift: List["SystemApplyDrift"]
    blockers: List["SystemApplyBlocker"]
    prompt: "SystemApplyPromptVerdict"
    system_view: "SystemApplyViewVerdict"
    prompt_op: Optional[ApplyOp] = None
    view_op: Optional[ApplyOp] = None
    warnings: List[str] = field(default_factory=list)
    default_resources: Optional[Dict[str, str]] = None
    adopted: List["SystemApplyAdoption"] = field(default_factory=list)
    # #4130: the plan's adoption line, so a refused or real run can drop or
    # restate it by identity.
    adoption_warning: Optional[str] = None
    # trinity-enterprise#1030: `SystemApplyResponse.summary`, per config group.
    summary: Dict[str, Dict] = field(default_factory=dict)
    # trinity-enterprise#1068: the snapshot's switch, stamped on each held
    # skill's `gate_set` op.
    unassign_on_failed_gate: bool = True


def _apply_change(field_name: str, action: str, code: str, *, current=None,
                  desired=None, note: Optional[str] = None) -> "SystemApplyChange":
    return SystemApplyChange(field=field_name, action=action, code=code,
                             current=current, desired=desired, note=note)


def _normalized_tags(tags) -> List[str]:
    """Lower/stripped, deduplicated, in declaration order: what `add_tag`
    stores, so a declared `Prod` compares equal to a stored `prod` (AC1)."""
    out: List[str] = []
    for tag in tags:
        normalized = str(tag).lower().strip()
        if normalized and normalized not in out:
            out.append(normalized)
    return out


def _desired_tags(system_name: str, default_tags, agent_tags) -> List[str]:
    return _normalized_tags([system_name, *(default_tags or []), *(agent_tags or [])])


def _desired_edges(agent_names: Dict[str, str], permissions) -> Dict[str, List[str]]:
    """The edges the manifest wants, per source: what `set_permissions` would
    STORE after create mode's writes — the last write per source wins (it is a
    full replacement), self-edges dropped (it never stores one),
    duplicates removed."""
    write_set, _count = resolve_permission_edges(agent_names, permissions)
    final: Dict[str, List[str]] = {}
    for source, targets in write_set:
        final[source] = list(targets)
    return {
        source: sorted({t for t in targets if t != source})
        for source, targets in final.items()
    }


def _folders_error(folders) -> Optional[str]:
    """`folders` must map `expose` / `consume` to booleans. Create mode does
    not check (and stays as it is); apply must, or a `null` would compare
    unequal on every run and break AC1."""
    if folders is None:
        return None
    if not isinstance(folders, dict):
        return "folders must be a mapping of expose / consume to true or false"
    unknown = sorted(str(k) for k in folders if k not in ("expose", "consume"))
    if unknown:
        return f"unknown folders key(s): {', '.join(unknown)} (expected expose, consume)"
    bad = sorted(str(k) for k, v in folders.items() if not isinstance(v, bool))
    if bad:
        return f"folders value(s) for {', '.join(bad)} must be true or false"
    return None


def _normalized_resources(resources) -> Tuple[Dict[str, str], Optional[str]]:
    """The declared `cpu` / `memory`, through create's own validators."""
    from services.agent_service.capabilities import normalize_cpu, normalize_memory
    from services.agent_service.crud import _get_default_resource

    if resources is None:
        return {}, None
    if not isinstance(resources, dict):
        return {}, "resources must be a mapping of cpu / memory"
    out: Dict[str, str] = {}
    try:
        if resources.get("cpu") not in (None, ""):
            out["cpu"] = normalize_cpu(resources["cpu"], _get_default_resource("cpu"))
        if resources.get("memory") not in (None, ""):
            out["memory"] = normalize_memory(resources["memory"], _get_default_resource("memory"))
    except ValueError as e:
        return {}, _failure_reason(e)[0]
    return out, None


def _schedule_entry_error(entry: dict, *, cron: Optional[str] = None,
                          timezone: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """(code, detail) when a row apply would create or update is invalid.

    The scheduler's own parser (#1472, #1823), so a row apply writes can
    always be armed. Create mode's gap (#2992: a manifest cron is never
    parsed) is left alone (AC6).
    """
    from services.schedule_validation import validate_cron_expression, validate_timezone

    try:
        _build_schedule_create(entry)
    except Exception as e:  # noqa: BLE001 — the writer's own model rejected it
        return "schedule_definition_invalid", _failure_reason(e)[0]
    cron = cron if cron is not None else entry.get("cron")
    tz = timezone if timezone is not None else entry.get("timezone", "UTC")
    try:
        validate_timezone(tz)
    except Exception as e:  # noqa: BLE001
        return "schedule_timezone_invalid", _failure_reason(e)[0]
    try:
        validate_cron_expression(cron, tz or "UTC")
    except Exception as e:  # noqa: BLE001
        return "schedule_cron_invalid", _failure_reason(e)[0]
    return None


def _well_formed_schedule_entries(cfg: SystemAgentConfig, name: str, blockers: List) -> List[dict]:
    """The declared schedule entries the writer's own model accepts.

    `validate_manifest` checks only that `name` / `cron` / `message` are
    PRESENT, so `{name: [daily]}` reaches here; matching hashes the name and
    would raise an unnamed 500. Each rejected entry is a
    `schedule_definition_invalid` blocker, and only accepted entries are
    matched.
    """
    accepted = []
    for index, entry in enumerate(cfg.schedules or []):
        try:
            _build_schedule_create(entry)
        except Exception as e:  # noqa: BLE001 — ScheduleCreate rejected a field type
            blockers.append(_apply_blocker(
                "schedule_definition_invalid", name,
                f"Schedule {index} of '{name}': {_failure_reason(e)[0]}",
                "Give each schedule a string name, cron and message."))
            continue
        accepted.append(entry)
    return accepted


def _schedule_view(entry_or_row) -> Dict:
    """The schedule fields a report shows. Never webhook tokens or secrets."""
    if isinstance(entry_or_row, dict):
        return {k: entry_or_row.get(k) for k in
                ("name", "cron", "message", "enabled", "timezone", "description", "model")
                if k in entry_or_row}
    row = entry_or_row
    return {
        "name": row.name, "cron": row.cron_expression, "message": row.message,
        "enabled": bool(row.enabled), "timezone": row.timezone,
        "description": row.description, "model": getattr(row, "model", None),
    }


def _template_schedule_rows(declared: List[dict]) -> List[SimpleNamespace]:
    """trinity-enterprise#984: stand-ins for the rows create will store for a
    template's declared schedules, field for field what
    `crud.reconcile_declared_schedules` writes (no `model`: it passes none)."""
    return [SimpleNamespace(name=e["name"], cron_expression=e["cron"], message=e["message"],
                            enabled=e["enabled"], timezone=e["timezone"],
                            description=e["description"], model=None)
            for e in declared]


def _created_schedule_changes(entries, rows) -> List[Tuple[ScheduleAction, Optional["SystemApplyChange"],
                                                           Optional[Tuple[str, str]]]]:
    """A created member's schedule actions, as the changes apply reports.

    One mapping, two consumers (P-D, trinity-enterprise#984): the executor
    runs it over its post-create read, the planner over the template's
    stand-in rows (`_template_schedule_rows`), so the dry run and the real run
    name the same changes. Each item is `(action, change, error)`: `error` is
    the `_schedule_entry_error` of a row apply would create or update (an
    update over the merged cron/timezone). `in_sync`, `ambiguous`,
    `declared_twice` and `unlinked` carry no change; each caller decides what
    refusing one means.
    """
    out = []
    # A fixed order: the post-create read is newest first, the stand-ins are
    # in template order, and the undeclared rows are listed in row order.
    rows = sorted(rows, key=lambda r: r.name)
    for action in resolve_declared_schedule_actions(entries, rows):
        field_name = f"schedule:{action.name}"
        change = error = None
        if action.kind == "create":
            error = _schedule_entry_error(action.entry)
            change = _apply_change(field_name, "write", "schedule_create",
                                   desired=_schedule_view(action.entry))
        elif action.kind == "update":
            error = _schedule_entry_error(
                action.entry,
                cron=action.fields.get("cron_expression", action.row.cron_expression),
                timezone=action.fields.get("timezone", action.row.timezone) or "UTC")
            change = _apply_change(
                field_name, "write", "schedule_update", current=action.current,
                desired=action.fields,
                note="the template's same-named schedule, updated to the manifest's fields")
        elif action.kind == "enabled_differs":
            change = _apply_change(
                field_name, "report", "enabled_differs",
                current=action.current["enabled"], desired=action.fields["enabled"],
                note="the template's schedule keeps its own enabled state")
        elif action.kind == "undeclared":
            change = _apply_change(field_name, "report", "schedule_undeclared",
                                   current=_schedule_view(action.row),
                                   note="declared by the template, not the manifest")
        out.append((action, change, error))
    return out


def _plan_existing_member(mp: ApplyMemberPlan, state: ApplyMemberState, manifest: SystemManifest,
                          snapshot: ApplySnapshot, desired_edges: Dict[str, List[str]],
                          declared_final: set, normalized_resources: Dict[str, str],
                          blockers: List) -> None:
    """Changes and writes for a live member the caller may manage."""
    from services.agent_service.crud import _get_default_resource

    cfg, name, short = mp.config, mp.name, mp.short_name
    labels = state.labels or {}

    # Tags: additive. Extra tags are not drift and are not reported.
    live_tags = set(_normalized_tags(state.tags))
    missing = [t for t in _desired_tags(manifest.name, manifest.default_tags, cfg.tags)
               if t not in live_tags]
    if state.untagged and manifest.name in missing:
        # trinity-enterprise#1030: the system tag on an untagged bare member
        # is an ADOPTION — written by the same additive `tag` op, reported
        # under its own code so the dry run cannot read as a routine tag.
        mp.changes.append(_apply_change(
            "members", "write", "member_adopted",
            current=sorted(live_tags), desired=[manifest.name],
            note=("declared under naming: bare; the system tag records membership from "
                  "here on. If one of the current tags is another system's name, this "
                  "agent will belong to two systems")))
        mp.ops.append(ApplyOp("tag", name, short, {"tag": manifest.name}))
        missing = [t for t in missing if t != manifest.name]
    if missing:
        mp.changes.append(_apply_change("tags", "write", "tag_missing",
                                        current=sorted(live_tags), desired=missing))
        mp.ops.extend(ApplyOp("tag", name, short, {"tag": t}) for t in missing)

    # Edges: missing ones added; a live edge between two declared members that
    # the manifest does not want is reported, never removed.
    live_edges = set(state.edges)
    wanted = desired_edges.get(name, [])
    add = [t for t in wanted if t not in live_edges]
    if add:
        mp.changes.append(_apply_change("permissions", "write", "permission_missing",
                                        current=sorted(live_edges & declared_final),
                                        desired=add))
        mp.ops.extend(ApplyOp("edge", name, short, {"target": t}) for t in add)
    extra = sorted((live_edges & declared_final) - set(wanted) - {name})
    if extra:
        mp.changes.append(_apply_change(
            "permissions", "report", "permission_extra", current=extra,
            note="apply never removes an edge; remove it by hand if it is unwanted"))
    # trinity#4985: the Permissions tab's rule (trinity#4577). A NEW edge its
    # owner cannot use is refused; a stored one is kept and reported.
    if state.owner_usable is not None:
        for target in add:
            if target not in state.owner_usable:
                blockers.append(_apply_blocker(
                    "permission_owner_cannot_use", name,
                    f"'{name}' -> '{target}': the owner of '{name}' has no access to "
                    f"'{target}', so this permission would have no effect.",
                    f"Share '{target}' with the owner of '{name}', or remove this edge "
                    "from the manifest."))
        no_effect = sorted(t for t in wanted if t in live_edges and t not in state.owner_usable)
        if no_effect:
            mp.changes.append(_apply_change(
                "permissions", "report", "permission_no_effect", current=no_effect,
                note=(f"stored, but the owner of '{name}' has no access to "
                      f"{', '.join(no_effect)}, so it has no effect; share them with the "
                      "owner, or remove the permission; a shared folder already mounted "
                      f"from {', '.join(no_effect)} stays until '{name}' restarts")))

    # Folders: only the declared keys.
    folder_write: Dict[str, bool] = {}
    if isinstance(cfg.folders, dict):
        live = {
            "expose": bool(getattr(state.folders, "expose_enabled", False)),
            "consume": bool(getattr(state.folders, "consume_enabled", False)),
        }
        for key in ("expose", "consume"):
            if key in cfg.folders and cfg.folders[key] != live[key]:
                folder_write[key] = cfg.folders[key]
                mp.changes.append(_apply_change(f"folders.{key}", "write", "folder_differs",
                                                current=live[key], desired=cfg.folders[key]))
    if folder_write:
        mp.ops.append(ApplyOp("folders", name, short, {
            "expose_enabled": folder_write.get("expose"),
            "consume_enabled": folder_write.get("consume"),
        }))

    # Resources: declared keys win as a per-agent override (P-F exception 2).
    stored = dict(state.resource_limits or {})
    resource_write: Dict[str, str] = {}
    label_mismatch = False
    for key, desired in normalized_resources.items():
        effective = (stored.get(key) or labels.get(f"trinity.{key}")
                     or _get_default_resource(key))
        if desired != effective:
            resource_write[key] = desired
            mp.changes.append(_apply_change(f"resources.{key}", "write", "resource_differs",
                                            current=effective, desired=desired,
                                            note="takes effect at the member's next restart"))
            if desired != labels.get(f"trinity.{key}"):
                label_mismatch = True
    if resource_write:
        # The omitted key keeps its stored value: `set_resource_limits` writes
        # both columns, and None would clear it.
        mp.ops.append(ApplyOp("resources", name, short, {
            "cpu": resource_write.get("cpu", stored.get("cpu")),
            "memory": resource_write.get("memory", stored.get("memory")),
        }))

    # Template: reported, never recreated. `kind` is create-only.
    live_template = labels.get("trinity.template") or ""
    if live_template != cfg.template:
        mp.changes.append(_apply_change(
            "template", "report", "template_differs", current=live_template or None,
            desired=cfg.template, note="apply never recreates an agent"))

    # Schedules.
    entries = _well_formed_schedule_entries(cfg, name, blockers)
    for action in resolve_declared_schedule_actions(entries, state.schedules):
        field_name = f"schedule:{action.name}"
        if action.kind == "create":
            error = _schedule_entry_error(action.entry)
            if error:
                blockers.append(_apply_blocker(error[0], name, f"Schedule '{action.name}': {error[1]}",
                                               "Fix the schedule in the manifest."))
                continue
            mp.changes.append(_apply_change(field_name, "write", "schedule_create",
                                            desired=_schedule_view(action.entry)))
            # Created as the AGENT OWNER, like a template-materialized row, so
            # the owner can still edit and delete it.
            mp.ops.append(ApplyOp("schedule_create", name, short, {
                "entry": action.entry, "owner_username": state.owner_username}))
        elif action.kind == "update":
            error = _schedule_entry_error(
                action.entry,
                cron=action.fields.get("cron_expression", action.row.cron_expression),
                timezone=action.fields.get("timezone", action.row.timezone) or "UTC",
            )
            if error:
                blockers.append(_apply_blocker(error[0], name, f"Schedule '{action.name}': {error[1]}",
                                               "Fix the schedule in the manifest."))
                continue
            # `update_schedule` is owner-or-admin and returns None otherwise —
            # silently. Refuse up front instead.
            if not (snapshot.caller_role == "admin" or action.row.owner_id == snapshot.caller_id):
                blockers.append(_apply_blocker(
                    "schedule_not_updatable_by_caller", name,
                    f"Schedule '{action.name}' on '{name}' belongs to another user; "
                    "only its owner or an admin can change it.",
                    "Ask the schedule's owner or an admin to run apply, or leave the "
                    "schedule's declared fields as they are."))
                continue
            mp.changes.append(_apply_change(field_name, "write", "schedule_update",
                                            current=action.current, desired=action.fields))
            mp.ops.append(ApplyOp("schedule_update", name, short, {
                "schedule_id": action.row.id, "fields": dict(action.fields)}))
        elif action.kind == "enabled_differs":
            mp.changes.append(_apply_change(
                field_name, "report", "enabled_differs",
                current=action.current["enabled"], desired=action.fields["enabled"],
                note="apply never arms or disarms a schedule; toggle it by hand"))
        elif action.kind == "undeclared":
            mp.changes.append(_apply_change(
                field_name, "report", "schedule_undeclared",
                current=_schedule_view(action.row),
                note="not in the manifest; left as it is"))
        elif action.kind == "unlinked":
            mp.changes.append(_apply_change(field_name, "report", "schedule_unlinked",
                                            current=_schedule_view(action.row)))
        elif action.kind == "ambiguous":
            blockers.append(_apply_blocker(
                "schedule_name_ambiguous", name,
                f"'{name}' has more than one schedule named '{action.name}'.",
                "Delete or rename the duplicate rows, then re-apply."))
        elif action.kind == "declared_twice":
            blockers.append(_apply_blocker(
                "schedule_declared_twice", name,
                f"The manifest declares schedule '{action.name}' twice for '{short}'.",
                "Keep one entry per schedule name."))

    # `restart_required`: the platform's own predicates over the container,
    # plus what this run's writes would leave the container out of step with.
    mp.restart_required = bool(state.restart_pending or label_mismatch or folder_write)


def _plan_created_member(mp: ApplyMemberPlan, state: ApplyMemberState, manifest: SystemManifest,
                         desired_edges: Dict[str, List[str]],
                         normalized_resources: Dict[str, str], blockers: List) -> None:
    """Changes and writes for a member apply will create.

    Create mode's semantics wherever create mode defines them (P-F), so a fresh
    install comes out as create mode would build it, but for the two stated
    differences, which need the post-create state and so are resolved by the
    executor: a template's same-named schedule, and a template resource that
    overrides a declared one. The schedules are also PREDICTED here from the
    template's rows when the snapshot read them (`state.template_schedules`,
    a list for `local:` or no template; None = not probed), through the
    mapping the executor uses (trinity-enterprise#984).
    """
    cfg, name, short = mp.config, mp.name, mp.short_name
    failure, template_schedules = state.template_failure, state.template_schedules

    if failure is not None:
        blockers.append(_apply_blocker(
            "template_unresolvable", name, f"Template '{cfg.template}': {failure.reason}",
            "Fix the template reference in the manifest."))

    tags = _desired_tags(manifest.name, manifest.default_tags, cfg.tags)
    mp.changes.append(_apply_change("tags", "write", "tag_missing", current=[], desired=tags))
    # The system tag is written by the executor right after create.
    mp.ops.extend(ApplyOp("tag", name, short, {"tag": t}) for t in tags if t != manifest.name)

    wanted = desired_edges.get(name, [])
    if wanted:
        mp.changes.append(_apply_change("permissions", "write", "permission_missing",
                                        current=[], desired=wanted))
        mp.ops.extend(ApplyOp("edge", name, short, {"target": t}) for t in wanted)

    if isinstance(cfg.folders, dict) and cfg.folders and _folders_error(cfg.folders) is None:
        # Both keys, an omitted one False, and nothing for `{}` (the template's
        # settings stand): create's `configure_folders`.
        expose = cfg.folders.get("expose", False)
        consume = cfg.folders.get("consume", False)
        mp.changes.append(_apply_change("folders", "write", "folder_differs",
                                        desired={"expose": expose, "consume": consume}))
        mp.ops.append(ApplyOp("folders", name, short,
                              {"expose_enabled": expose, "consume_enabled": consume}))

    if normalized_resources:
        mp.changes.append(_apply_change(
            "resources", "report", "pending_template_resolution", desired=normalized_resources,
            note="compared with the template's resources once the member is created; a "
                 "template value that differs is overridden before its first start"))
        mp.ops.append(ApplyOp("created_resources", name, short,
                              {"declared": dict(normalized_resources)}))

    entries = _well_formed_schedule_entries(cfg, name, blockers)
    rows = _template_schedule_rows(template_schedules or [])
    for action, change, error in _created_schedule_changes(entries, rows):
        if action.kind == "declared_twice":
            blockers.append(_apply_blocker(
                "schedule_declared_twice", name,
                f"The manifest declares schedule '{action.name}' twice for '{short}'.",
                "Keep one entry per schedule name."))
        elif error:
            blockers.append(_apply_blocker(error[0], name, f"Schedule '{action.name}': {error[1]}",
                                           "Fix the schedule in the manifest."))
        elif change is not None and template_schedules is not None:
            mp.changes.append(change)
    # The stand-in rows come from the template normalizer, one per name, so
    # `ambiguous` cannot occur here; the executor refuses it over a real read.
    # The executor re-reads whenever the template brings rows (or may), so
    # a template-only row is reported by both runs even with no manifest entry.
    re_read = template_schedules is None or bool(template_schedules)
    if entries or re_read:
        mp.ops.append(ApplyOp("created_schedules", name, short,
                              {"entries": entries, "re_read": re_read}))
    if template_schedules is None:  # not probed (`github:`): pending is the preview
        mp.changes.extend(_pending_schedule_changes(entries, re_read))


def _pending_schedule_changes(entries: List[dict], re_read: bool) -> List["SystemApplyChange"]:
    """A created member's schedule lines while they are unresolved
    (trinity-enterprise#984): the dry run's for an unprobed (`github:`)
    template, and the real run's when the executor never read them back
    (`_apply_report`). Pending, never a prediction presented as done."""
    lines = [_apply_change(
        f"schedule:{entry['name']}", "write", "pending_template_resolution",
        desired=_schedule_view(entry),
        note="created, or a same-named schedule from the template updated to these "
             "fields, after the member is created") for entry in entries]
    if re_read:
        lines.append(_apply_change(
            "schedules", "report", "pending_template_resolution",
            note="the template's own schedules are known once the member is created"))
    return lines


def _plan_skills(mp: ApplyMemberPlan, state: Optional[ApplyMemberState],
                 snapshot: ApplySnapshot, blockers: List) -> None:
    """trinity-enterprise#1030: `skills:` / `skill_sets:`. `state` is None for
    a member apply will create."""
    from services.system_apply import skills as apply_skills
    apply_skills.plan(
        mp, held_skills=None if state is None else state.skills,
        held_sets=None if state is None else state.skill_sets,
        skill_verdicts=snapshot.skill_verdicts, set_verdicts=snapshot.skill_set_verdicts,
        blockers=blockers, apply_change=_apply_change, apply_blocker=_apply_blocker,
        make_op=ApplyOp)


def _plan_gates(mp: ApplyMemberPlan, state: Optional[ApplyMemberState], blockers: List,
                unassign_on_failure: bool = True) -> None:
    """trinity-enterprise#1030 CP3: `gates:`, validated through the gate
    map's own public validator."""
    from services.system_apply import gates as apply_gates
    apply_gates.plan(
        mp, stored=None if state is None else state.gates, blockers=blockers,
        apply_change=_apply_change, apply_blocker=_apply_blocker, make_op=ApplyOp,
        skill_names=None if state is None else state.skill_names,
        via_sets=None if state is None else state.skill_via_sets,
        unassign_on_failure=unassign_on_failure)


_DECLARED_ONLY_LIVE_NOTE = (
    "a live agent holds this name; apply never deletes it and never reconciles it. Remove "
    "`deploy: false` to manage it as a member, or delete it by hand if it is unwanted")
# #4131: `deploy: false` governs apply only. Restart and teardown reach a
# declared-only name that is a member by the system tag (or, in prefixed mode,
# by the `<system>-` prefix of an untagged name).
_DECLARED_ONLY_TAGGED_NOTE = (
    "this agent carries the system tag '{system}', so restarting the system restarts it "
    "and a teardown of the system removes it; `deploy: false` governs apply only. Remove "
    "the tag by hand (DELETE /api/agents/{name}/tags/{system}, or the untag_agent tool) "
    "if it should stay out")
_DECLARED_ONLY_PREFIXED_NOTE = (
    "this agent is untagged but its name starts with '{system}-', so restarting the system "
    "restarts it and a teardown of the system removes it; `deploy: false` governs apply "
    "only. Rename the agent if it should stay out")
_TEMPLATE_NOT_IN_CATALOG_NOTE = (
    "apply never adds a template to the catalog; an admin adds it in Settings")


def _plan_declared_only(mp: ApplyMemberPlan, state: ApplyMemberState,
                        system: str = "") -> None:
    """trinity-enterprise#1030 CP5: a `deploy: false` member is named, never
    run — reports only, no op, whatever else it declares."""
    if state.blocked:
        mp.verdict = "blocked"
        return
    mp.verdict = "declared_only"
    template = mp.config.template
    if state.template_in_catalog:
        mp.changes.append(_apply_change("template", "report", "template_in_catalog",
                                        desired=template))
    else:
        mp.changes.append(_apply_change("template", "report", "template_not_in_catalog",
                                        desired=template, note=_TEMPLATE_NOT_IN_CATALOG_NOTE))
    if state.live:
        mp.changes.append(_apply_change("members", "report", "declared_only_member_live",
                                        current=mp.name, note=_DECLARED_ONLY_LIVE_NOTE))
    if state.tagged_by_system:  # #4131
        mp.changes.append(_apply_change(
            "members", "report", "declared_only_member_tagged", current=mp.name,
            note=_DECLARED_ONLY_TAGGED_NOTE.format(system=system, name=mp.name)))
    elif state.prefixed_by_system:  # #4131
        mp.changes.append(_apply_change(
            "members", "report", "declared_only_member_prefixed", current=mp.name,
            note=_DECLARED_ONLY_PREFIXED_NOTE.format(system=system)))


def _plan_seats(mp: ApplyMemberPlan, state: Optional[ApplyMemberState],
                snapshot: ApplySnapshot) -> None:
    """trinity-enterprise#1030 CP4: `seat:` and `person_seats:`, through the
    assignment module's optional hooks; unobserved without them. A seat is
    written only when the caller passes the grant gate
    (`snapshot.grant_writer`); else reported as held back."""
    from services.system_apply import seats as apply_seats
    read = snapshot.members.get(mp.short_name)
    apply_seats.plan(
        mp, seat=None if state is None else state.seat,
        people=None if state is None else state.person_seats, creating=state is None,
        seat_writer=snapshot.grant_writer, apply_change=_apply_change, make_op=ApplyOp,
        member=None if read is None else read.member_seat,
        member_writer=_member_writer(state, snapshot))


def _member_writer(state: Optional[ApplyMemberState], snapshot: ApplySnapshot) -> bool:
    """trinity-enterprise#1174: may the caller write the `holder: member` seat
    on this member? An admin in a signed-in session: on any member apply
    manages. Any other admin person (`can_seat_member`, ruling T2 — e.g. the
    Regent's controller key): only on a member this run creates, or one the
    caller owns (E4: a personal admin key must not share an unrelated agent)."""
    if snapshot.grant_writer:
        return True
    if not snapshot.member_writer:
        return False
    return state is None or state.owner_username == snapshot.caller_username


def _plan_grants(mp: ApplyMemberPlan, state: Optional[ApplyMemberState],
                 snapshot: ApplySnapshot, blockers: List) -> None:
    """trinity-enterprise#1030 CP2: `grants:`. Written only when the caller
    passes the grant route's gate (`snapshot.grant_writer`); else reported."""
    from services.system_apply import grants as apply_grants
    apply_grants.plan(
        mp, held=None if state is None else state.grants, grant_writer=snapshot.grant_writer,
        blockers=blockers, apply_change=_apply_change, apply_blocker=_apply_blocker,
        make_op=ApplyOp)


def _plan_run_limits(mp: ApplyMemberPlan, state: Optional[ApplyMemberState],
                     snapshot: ApplySnapshot) -> None:
    """trinity-enterprise#1512: `run_limits:`. Written when unset or still
    the declared value, by a caller the guardrails route admits."""
    from services.system_apply import run_limits as apply_run_limits
    apply_run_limits.plan(
        mp, stored=None if state is None else state.run_limits_stored,
        writer=snapshot.run_limits_writers.get(mp.name, False),
        apply_change=_apply_change, make_op=ApplyOp)


def resolve_apply_plan(manifest: SystemManifest, snapshot: ApplySnapshot) -> ApplyPlan:
    """The per-member verdicts, the drift, every blocker, and the write-set.

    Pure over `manifest` and `snapshot` (the template preflight reads a local
    template file, as create's dry run does). A member whose only differences
    are reports is `unchanged`: AC1 counts writes.
    """
    system = manifest.name
    agent_names = declared_names(manifest)
    declared_final = set(agent_names.values())
    blockers: List[SystemApplyBlocker] = list(snapshot.blockers)
    # trinity-enterprise#1030 CP5: edges resolve over deployed members only.
    desired_edges = _desired_edges(
        {s: n for s, n in agent_names.items() if manifest.agents[s].deploy}, manifest.permissions)
    warnings: List[str] = []

    members: Dict[str, ApplyMemberPlan] = {}
    for short, cfg in manifest.agents.items():
        name = agent_names[short]
        state = snapshot.members.get(short) or ApplyMemberState(short_name=short, name=name)
        mp = ApplyMemberPlan(name=name, short_name=short, verdict="unchanged", config=cfg)
        members[short] = mp
        before = len(blockers)

        if state.declared_only:  # trinity-enterprise#1030 CP5
            _plan_declared_only(mp, state, manifest.name)
            continue

        folders_error = _folders_error(cfg.folders)
        if folders_error:
            blockers.append(_apply_blocker("folders_invalid", name, folders_error,
                                           "Use `folders: {expose: true|false, consume: true|false}`."))
        normalized_resources, resources_error = _normalized_resources(cfg.resources)
        if resources_error:
            blockers.append(_apply_blocker("resources_invalid", name, resources_error,
                                           "Use a supported cpu / memory value, quoted."))

        if state.status == "absent" and not state.blocked:
            mp.creating = True
            _plan_created_member(mp, state, manifest, desired_edges, normalized_resources,
                                 blockers)
            _plan_gates(mp, None, blockers)
            _plan_skills(mp, None, snapshot, blockers)
            _plan_grants(mp, None, snapshot, blockers)
            _plan_seats(mp, None, snapshot)
            _plan_run_limits(mp, None, snapshot)
            mp.verdict = "create"
        elif state.status == "managed" and not state.blocked:
            _plan_existing_member(mp, state, manifest, snapshot, desired_edges,
                                  declared_final, normalized_resources, blockers)
            _plan_gates(mp, state, blockers, snapshot.unassign_on_failed_gate)
            _plan_skills(mp, state, snapshot, blockers)
            _plan_grants(mp, state, snapshot, blockers)
            _plan_seats(mp, state, snapshot)
            _plan_run_limits(mp, state, snapshot)
            mp.verdict = "update" if mp.ops else "unchanged"
        else:
            mp.verdict = "blocked"
        if len(blockers) > before or state.blocked:
            mp.verdict = "blocked"

    # A member that consumes shared folders mounts every exposing agent it may
    # call, so a new edge from it, or a peer's expose flipping, changes the
    # mounts it must have. Predicted here; the real run re-reads the
    # platform's predicate for every existing member after its writes.
    expose_flips = any(
        op.kind == "folders" and op.args.get("expose_enabled") is not None
        for mp in members.values() for op in mp.ops)
    for short, mp in members.items():
        state = snapshot.members.get(short)
        if mp.creating or mp.verdict == "blocked" or state is None or state.status != "managed":
            continue
        consumes = bool(getattr(state.folders, "consume_enabled", False))
        for op in mp.ops:
            if op.kind == "folders" and op.args.get("consume_enabled") is not None:
                consumes = bool(op.args["consume_enabled"])
        if consumes and (expose_flips or any(op.kind == "edge" for op in mp.ops)):
            mp.restart_required = True

    # Drift: tagged members the manifest does not declare (AC3). Reported,
    # never touched. A prefix-only one never gets here: it blocks.
    drift: List[SystemApplyDrift] = []
    if snapshot.membership.tags_readable:
        for member in snapshot.membership.members:
            if member in declared_final:
                continue
            evidence = snapshot.membership.evidence.get(member)
            if evidence not in ("tag", "both"):
                continue
            note = None
            if any(re.fullmatch(re.escape(d) + r"_\d+(?:_\d+)*", member) for d in declared_final):
                note = ("suffixed copy from an earlier create-mode deploy; apply never "
                        "removes it")
            drift.append(SystemApplyDrift(name=member, evidence=evidence, note=note))

    # The platform prompt: admin only, the same gate as deploy.
    prompt_op = None
    if not manifest.prompt:
        prompt = SystemApplyPromptVerdict(verdict="not_declared")
    elif snapshot.stored_prompt == manifest.prompt:
        prompt = SystemApplyPromptVerdict(verdict="unchanged")
    elif snapshot.caller_is_admin:
        prompt = SystemApplyPromptVerdict(
            verdict="update",
            note="running agents pick up the new prompt at their next start")
        prompt_op = ApplyOp("prompt", None, "", {"prompt": manifest.prompt})
    else:
        prompt = SystemApplyPromptVerdict(
            verdict="requires_admin",
            note="prompt_requires_admin: the platform-wide prompt changes every agent's "
                 "instructions, so only an admin may change it; nothing was written")

    # The auto-created system view.
    view_op = None
    if not manifest.system_view:
        view = SystemApplyViewVerdict(verdict="not_requested")
    else:
        marker = SYSTEM_VIEW_AUTO_DESCRIPTION.format(system_name=system)
        matches = [
            v for v in snapshot.views
            if getattr(v, "description", None) == marker
            and system in [str(t).lower().strip() for t in (getattr(v, "filter_tags", None) or [])]
        ]
        if not matches:
            view = SystemApplyViewVerdict(verdict="create")
            view_op = ApplyOp("view", None, "", {})
        elif len(matches) == 1:
            found, wanted_view = matches[0], manifest.system_view
            changes = [
                _apply_change(f"system_view.{attr}", "report", "view_differs",
                              current=getattr(found, live_attr, None), desired=value)
                for attr, live_attr, value in (
                    ("name", "name", wanted_view.name), ("icon", "icon", wanted_view.icon),
                    ("color", "color", wanted_view.color),
                    ("shared", "is_shared", wanted_view.shared))
                if getattr(found, live_attr, None) != value
            ]
            view = SystemApplyViewVerdict(verdict="unchanged", id=found.id, changes=changes)
        else:
            view = SystemApplyViewVerdict(verdict="ambiguous")
            warnings.append(
                f"More than one system view is marked as {system}'s auto-created view; "
                "apply created none and changed none.")

    # trinity#4985: a stored edge with no effect is kept, and said in words.
    for mp in members.values():
        for c in mp.changes:
            if c.code == "permission_no_effect":
                warnings.extend(
                    f"'{mp.name}' -> '{t}' is stored but has no effect: the owner of "
                    f"'{mp.name}' has no access to '{t}'. Share '{t}' with them, or remove "
                    f"the permission. A shared folder already mounted from '{t}' stays until "
                    f"'{mp.name}' restarts." for t in c.current or [])

    # trinity-enterprise#1030 (T1 = A): adoption is the moment an agent joins
    # the system's restart and teardown, so it is listed on its own and said
    # in plain words, never folded silently into `update`.
    adopted = [
        SystemApplyAdoption(name=mp.name, tags=list(c.current or []))
        for mp in members.values() if mp.verdict != "blocked"
        for c in mp.changes if c.code == "member_adopted"
    ]
    adoption_warning = _adoption_line(system, adopted, done=False)
    if adoption_warning:
        warnings.append(adoption_warning)

    # trinity-enterprise#1030 CP2: a grant the caller's credential could not
    # write is loud — a top-level summary entry and one warning line, beside
    # the per-member report (theme 3: held-back writes are never only a line).
    from services.system_apply import grants as apply_grants
    grants_summary, grants_warning = apply_grants.summarize(members)
    if grants_warning:
        warnings.append(grants_warning)
    # The same for a seat: the grant gate, the same loud shape.
    from services.system_apply import seats as apply_seats
    seats_held_back, seats_warning = apply_seats.summarize(members)
    if seats_warning:
        warnings.append(seats_warning)
    # trinity-enterprise#1512: run limits the caller may not set, the same shape.
    from services.system_apply import run_limits as apply_run_limits
    limits_held_back, limits_warning = apply_run_limits.summarize(members)
    if limits_warning:
        warnings.append(limits_warning)
    limits_raised, raised_warning = apply_run_limits.summarize_raised(members)
    if raised_warning:
        warnings.append(raised_warning)
    # trinity-enterprise#1030 CP6: one summary per config group, each
    # {write, report, unobserved}; and each member's unobserved groups.
    from services.system_apply import summary as apply_summary
    for mp in members.values():
        if mp.verdict != "blocked":
            mp.unobserved = apply_summary.member_unobserved(mp)
    summary = apply_summary.build(
        members, extras={"grants": {"held_back": grants_summary["held_back"]},
                         "roles": {"held_back": seats_held_back},
                         "run_limits": {"held_back": limits_held_back,
                                        "raised": limits_raised}})

    return ApplyPlan(
        system_name=system, agent_names=agent_names, members=members, drift=drift,
        blockers=blockers, prompt=prompt, system_view=view, prompt_op=prompt_op,
        view_op=view_op, warnings=warnings, default_resources=snapshot.default_resources,
        adopted=adopted, adoption_warning=adoption_warning, summary=summary,
        unassign_on_failed_gate=snapshot.unassign_on_failed_gate,
    )


def _adoption_line(system: str, adopted: List["SystemApplyAdoption"], *, done: bool) -> Optional[str]:
    """The adoption sentence: the plan's (`will be`), or a real run's over the
    members whose system tag landed (`was` / `were`, #4130)."""
    if not adopted:
        return None
    names = ", ".join(a.name for a in adopted)
    count = f"{len(adopted)} agent{'s' if len(adopted) != 1 else ''}"
    verb = ("were" if len(adopted) != 1 else "was") if done else "will be"
    return (
        f"{count} {verb} adopted into '{system}' by adding the tag '{system}': "
        f"{names}. From then on, restarting the system restarts them and a "
        f"teardown of the system removes them too."
        # #4131: a default export infers `prefixed` once a member carries the
        # prefix and would omit the bare members; name the explicit export.
        + (f" Export this system with ?naming=bare (get_system_manifest naming=\"bare\"), "
           f"since an adopted name starts with '{system}-'. While a tagged member's "
           f"name starts with '{system}-', restart, teardown, the system view and export "
           f"read the system as prefixed, so an untagged '{system}-*' agent is reached "
           f"by name too."
           if any(a.name.startswith(f"{system}-") for a in adopted) else ""))


# ----------------------------------------------------------------------------
# Execution under a lease, and the orchestrator.
# ----------------------------------------------------------------------------

APPLY_LOCK_TTL_SECONDS = 900
# Renew every TTL/3 for the whole run: creation is serial and a `github:`
# clone can outlive a fixed TTL.
APPLY_LEASE_RENEW_SECONDS = APPLY_LOCK_TTL_SECONDS / 3


class ApplyLeaseKeeper:
    """Renews the apply lock from acquisition to release; raises a stop flag.

    Any renewal result but OWNED — LOST (another holder, or a lapse), or
    DEGRADED (Redis error) — stops the run: the in-flight write finishes and
    every later write and start is reported `lock_lost`. Continuing on
    DEGRADED would be the fail-open the lock exists to avoid.
    Renewal is the atomic compare-and-expire, so a stale holder can never
    extend a successor's lease.

    The renewals run on the event loop, and the writes are synchronous: a
    write that blocks the loop past the TTL lets the lease lapse in Redis
    before the keeper runs again, and a successor may take it. So `ok` also
    keeps a conservative local DEADLINE — the time a renewal (or the
    acquisition) was ISSUED plus the TTL, minus a margin — and refuses every
    write after it whether or not the keeper got to run. Ownership as Redis
    sees it is never older than that deadline assumes.
    """

    def __init__(self, lock: SingleFlightLock, interval: float, *, ttl: float,
                 issued_at: float):
        self._lock = lock
        self._interval = interval
        self._ttl = ttl
        self._margin = min(30.0, ttl * 0.1)
        self._deadline = issued_at + ttl - self._margin
        self._task: Optional["asyncio.Task"] = None
        self.lost: Optional[LeaseState] = None

    @property
    def ok(self) -> bool:
        if self.lost is None and time.monotonic() >= self._deadline:
            self.lost = LeaseState.LOST  # may have lapsed while the loop was blocked
        return self.lost is None

    def _renew(self) -> LeaseState:
        issued = time.monotonic()
        state = self._lock.refresh_if_owned()
        if state is LeaseState.OWNED:
            self._deadline = issued + self._ttl - self._margin
        return state

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            while self.lost is None:
                await asyncio.sleep(self._interval)
                if not self.ok:
                    return
                state = await asyncio.to_thread(self._renew)
                if state is not LeaseState.OWNED and self.lost is None:
                    self.lost = state
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — an unknown is not ownership
            self.lost = LeaseState.DEGRADED

    def confirm(self) -> LeaseState:
        """Renew now: ownership is confirmed immediately before the first write."""
        if not self.ok:
            return self.lost
        state = self._renew()
        if state is not LeaseState.OWNED and self.lost is None:
            self.lost = state
        return state

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


@dataclass
class ApplyOutcome:
    """What a real run did, counted from the writers' return values."""

    failed: List["SystemApplyFailure"] = field(default_factory=list)
    created: List[str] = field(default_factory=list)
    started: List[str] = field(default_factory=list)
    succeeded: int = 0
    writes_ok: Dict[str, int] = field(default_factory=dict)  # name -> landed writes
    tags_written: List[str] = field(default_factory=list)
    # #4130: (name, step, key) of every write that landed — `key` is what the
    # write wrote (the skill, set, gate's skill, capability, seat, edge target,
    # tag), None for a member-wide write — and (name, tag) of every tag that
    # landed: the result counts and lists only what happened.
    landed: set = field(default_factory=set)
    tags_landed: set = field(default_factory=set)
    member_failed: set = field(default_factory=set)
    # (member, gate key) of every planned gate write that has not landed. Seeded
    # with all of them, so a skipped or lost write holds its skill back too.
    gates_unlanded: set = field(default_factory=set)
    extra_changes: Dict[str, List] = field(default_factory=dict)
    # trinity-enterprise#984: created members whose schedules were read back
    # after create, so `extra_changes` carries their schedule changes.
    schedules_reported: set = field(default_factory=set)
    restart_required: Dict[str, bool] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


def _default_start_agent_fn():
    """The start function, resolved at call time (same reason, and same unit
    seam, as `_default_create_agent_fn`): the `routers/agents` facade over
    `lifecycle.start_agent_internal`, one created member at a time."""
    from routers.agents import start_agent_internal
    return start_agent_internal


def _member_agent_config(name: str, cfg: SystemAgentConfig,
                         default_resources: Optional[Dict[str, str]]) -> AgentConfig:
    """The `AgentConfig` create mode builds for a member, field for field
    (bootstrap equivalence). The resources dict is copied so the create path's
    template merge never writes into the parsed manifest; the fleet default
    was read by the snapshot (create mode reads the same setting per member)."""
    if not cfg.resources and default_resources is None:
        raise ValueError("the default agent resources were not read")
    return AgentConfig(
        name=name,
        template=cfg.template,
        resources=dict(cfg.resources) if cfg.resources else dict(default_resources),
        kind=cfg.kind,
        runtime=cfg.runtime,
        runtime_model=cfg.runtime_model,
        run_limits=cfg.run_limits,  # trinity-enterprise#1512
    )


async def execute_apply_plan(
    plan: ApplyPlan,
    manifest: SystemManifest,
    current_user: User,
    request: Optional[Request],
    create_agent_fn: Callable,
    start_agent_fn: Callable,
    lease: ApplyLeaseKeeper,
) -> ApplyOutcome:
    """Write the plan. Writes only; no exception escapes once a write happened.

    Order: create each absent member and tag it with the system tag at once
    -> keep only the writes that name members which exist (existing +
    created), as create scopes to `created_map`, so nothing is ever written for
    an agent whose create failed -> tags, edges, folders, resource overrides,
    schedules (a created member's against a fresh post-create read), prompt,
    view -> start the created members one at a time. The lease's stop flag is
    checked before every write and every start.
    """
    out = ApplyOutcome()
    system = plan.system_name
    by_name = {mp.name: mp for mp in plan.members.values()}

    def fail(name: str, short: str, step: str, reason: str, key=None) -> None:
        out.failed.append(SystemApplyFailure(name=name, short_name=short, step=step,
                                             reason=reason, key=_write_key(key)))
        if name in by_name:
            out.member_failed.add(name)

    def lost(name: str, short: str, step: str, key=None) -> bool:
        if lease.ok:
            return False
        fail(name, short, step, "lock_lost: the apply lock was lost before this write; re-apply",
             key)
        return True

    async def attempt(name: str, short: str, step: str, write, key=None) -> bool:
        """One write. `key` is what it writes (a string, or a list when one
        write lands several, e.g. a skill assignment), so the result counts and
        names each write by its own key, never per member and step (#4130)."""
        if lost(name, short, step, key):
            return False
        try:
            result = write()
            if asyncio.iscoroutine(result):
                result = await result
        except Exception as e:  # noqa: BLE001 — recorded per write, the run continues (P-C)
            fail(name, short, step, _failure_reason(e)[0], key)
            return False
        if result is False or result is None:
            fail(name, short, step, "the write was refused or stored nothing", key)
            return False
        out.succeeded += 1
        out.writes_ok[name] = out.writes_ok.get(name, 0) + 1
        for k in (key if isinstance(key, (list, tuple)) else [key]):
            out.landed.add((name, step, k))
        return True

    # 1. Create absent members; tag each with the system tag first.
    for mp in plan.members.values():
        if not mp.creating:
            continue
        # Built INSIDE the attempt: nothing may raise past a write (P-C).
        created = await attempt(mp.name, mp.short_name, "create", lambda m=mp: _created(
            create_agent_fn(config=_member_agent_config(m.name, m.config, plan.default_resources),
                            current_user=current_user, request=request,
                            skip_name_sanitization=True)))
        if not created:
            continue
        out.created.append(mp.name)
        tagged = await attempt(mp.name, mp.short_name, "tag",
                               lambda n=mp.name: _tag_stored(n, system), key=system)
        if tagged:
            out.tags_written.append(mp.name)
            out.tags_landed.add((mp.name, system))
        else:
            # The next apply would refuse it as name-only evidence; say so.
            out.failed[-1].reason += (
                f"; '{mp.name}' was created but not tagged '{system}', so the next apply "
                f"refuses it until you add the tag (POST /api/agents/{mp.name}/tags/{system})")

    exists = {mp.name for mp in plan.members.values()
              if not mp.creating and mp.verdict != "declared_only"} | set(out.created)

    # 2. The remaining writes, phase by phase, filtered to members that exist.
    ops = [op for mp in plan.members.values() for op in mp.ops]
    out.gates_unlanded = {(op.member, op.args["skill"]) for op in ops if op.kind == "gate_set"}
    for phase in _APPLY_OP_PHASES:
        for op in (o for o in ops if o.kind == phase):
            step = _APPLY_OP_STEP[op.kind]
            if op.member not in exists:
                if op.kind == "created_schedules" and not op.args["entries"]:
                    continue  # a re-read only: no write was planned, none skipped
                fail(op.member, op.short_name, step,
                     "skipped_member_not_created: the member was not created")
                continue
            if op.kind == "edge" and op.args["target"] not in exists:
                fail(op.member, op.short_name, step,
                     f"skipped_member_not_created: '{op.args['target']}' was not created")
                continue
            try:
                await _run_op(op, current_user, out, attempt, request=request)
            except Exception as e:  # noqa: BLE001 — never lose the report after a write
                fail(op.member, op.short_name, step, _failure_reason(e)[0])

    # 3. The platform prompt and the view.
    if plan.prompt_op is not None:
        await attempt(system, "", "prompt",
                      lambda: db.set_setting("trinity_prompt", plan.prompt_op.args["prompt"]))
    if plan.view_op is not None:
        await attempt(system, "", "system_view", lambda: create_system_view(
            system_name=system, system_view=manifest.system_view,
            default_tags=manifest.default_tags, owner_id=str(current_user.id)))

    # 4. Start the members this run created, one at a time, never an existing one.
    for name in out.created:
        mp = by_name[name]
        if await attempt(name, mp.short_name, "start", lambda n=name: _started(start_agent_fn(n))):
            out.started.append(name)

    # 5. `restart_required` for EVERY existing member once anything landed,
    # from the platform's predicates over its container as it now is: a write
    # on one member (a new edge, a peer's expose) changes which shared-folder
    # mounts another must have.
    if out.succeeded:
        for mp in plan.members.values():
            # #4130: a declared-only member is never run nor written; nothing to re-read.
            if mp.creating or mp.verdict == "declared_only":
                continue
            try:
                container = _member_container(mp.name)
                if _container_labels(container) is None:
                    raise RuntimeError("the container could not be read")
                out.restart_required[mp.name] = await _restart_pending(mp.name, container)
            except Exception:  # noqa: BLE001 — keep the plan's prediction, and say so
                out.warnings.append(
                    f"restart_required for '{mp.name}' could not be re-read after the "
                    "writes; the plan's prediction is shown.")
    return out


def _write_key(key) -> Optional[str]:
    """`SystemApplyFailure.key`: what the failed write was for, joined when
    one write carries several."""
    if isinstance(key, (list, tuple)):
        return ", ".join(str(k) for k in key) or None
    return None if key is None else str(key)


async def _created(awaitable) -> bool:
    await awaitable
    return True


async def _started(awaitable) -> bool:
    await awaitable
    return True


def _tag_stored(name: str, tag: str) -> bool:
    return tag in (db.add_agent_tag(name, tag) or [])


async def _run_op(op: ApplyOp, current_user: User, out: ApplyOutcome, attempt,
                  request: Optional[Request] = None) -> None:
    name, short = op.member, op.short_name
    if op.kind == "tag":
        if await attempt(name, short, "tag", lambda: _tag_stored(name, op.args["tag"]),
                         key=op.args["tag"]):
            out.tags_landed.add((name, op.args["tag"]))
            if name not in out.tags_written:
                out.tags_written.append(name)
    elif op.kind == "edge":
        target = op.args["target"]
        await attempt(name, short, "permissions", lambda: (
            db.add_agent_permission(name, target, current_user.username) is not None
            or bool(db.is_agent_permitted(name, target))), key=target)
    elif op.kind == "folders":
        await attempt(name, short, "folders", lambda: db.upsert_shared_folder_config(
            agent_name=name, expose_enabled=op.args["expose_enabled"],
            consume_enabled=op.args["consume_enabled"]))
    elif op.kind == "resources":
        await attempt(name, short, "resources", lambda: db.set_resource_limits(
            name, memory=op.args["memory"], cpu=op.args["cpu"]))
    elif op.kind == "created_resources":
        await _apply_created_resources(op, out, attempt)
    elif op.kind == "schedule_create":
        await attempt(name, short, "schedules", lambda: db.create_schedule(
            agent_name=name, username=op.args["owner_username"],
            schedule_data=_build_schedule_create(op.args["entry"])))
    elif op.kind == "schedule_update":
        await attempt(name, short, "schedules", lambda: db.update_schedule(
            op.args["schedule_id"], current_user.username, op.args["fields"]))
    elif op.kind == "created_schedules":
        await _apply_created_schedules(op, current_user, out, attempt)
    elif op.kind in ("skill_assign", "skill_set_assign"):  # trinity-enterprise#1030
        from dependencies import acting_agent_name
        from services.system_apply import skills as apply_skills
        await apply_skills.run(op, current_user, out, attempt, apply_change=_apply_change,
                               acting_agent=acting_agent_name(current_user))
    elif op.kind == "run_limits":  # trinity-enterprise#1512
        from services.system_apply import run_limits as apply_run_limits
        await apply_run_limits.run(op, out, attempt)
    elif op.kind == "grant":  # trinity-enterprise#1030 CP2
        from services.system_apply import grants as apply_grants
        await apply_grants.run(op, current_user, out, attempt, request=request)
    elif op.kind == "gate_set":  # trinity-enterprise#1030 CP3
        from services.system_apply import gates as apply_gates
        await apply_gates.run(op, current_user, out, attempt, request=request,
                              apply_change=_apply_change)
    elif op.kind == "seat_set":  # trinity-enterprise#1030 CP4
        from services.system_apply import seats as apply_seats
        await apply_seats.run(op, current_user, out, attempt)
    elif op.kind == "member_seat_set":  # trinity-enterprise#1174
        from services.system_apply import seats as apply_seats
        await apply_seats.run_member(op, current_user, out, attempt, request=request)


async def _apply_created_resources(op: ApplyOp, out: ApplyOutcome, attempt) -> None:
    """A member apply created runs with its TEMPLATE's resources (create keeps
    template-wins, AC6). A declared key the template overrode is written as an
    override now, before the member's start, so the platform's start path
    recreates it with the declared values once (P-A)."""
    name, short = op.member, op.short_name
    try:
        labels = _container_labels(_member_container(name))
    except Exception:  # noqa: BLE001
        labels = None
    if labels is None:
        out.failed.append(SystemApplyFailure(
            name=name, short_name=short, step="resources",
            reason="the created member's container could not be read; its declared "
                   "resources were not compared"))
        out.member_failed.add(name)
        return
    differs = {k: v for k, v in op.args["declared"].items() if labels.get(f"trinity.{k}") != v}
    changes = out.extra_changes.setdefault(name, [])
    for key, desired in differs.items():
        changes.append(_apply_change(
            f"resources.{key}", "write", "resource_differs",
            current=labels.get(f"trinity.{key}"), desired=desired,
            note="the template's value; overridden before the member's first start"))
    if differs:
        await attempt(name, short, "resources", lambda: db.set_resource_limits(
            name, memory=differs.get("memory"), cpu=differs.get("cpu")))


async def _apply_created_schedules(op: ApplyOp, current_user: User, out: ApplyOutcome,
                                   attempt) -> None:
    """P-D's one re-read: the template materialized its own rows inside create,
    so a created member's schedules are resolved against a FRESH read. If that
    read fails they go to `failed[]`, never to an unfiltered create (the open
    failure `create_schedules` falls back to)."""
    name, short = op.member, op.short_name
    try:
        rows = list(db.list_agent_schedules(name) or [])
    except Exception as e:  # noqa: BLE001
        reason = _failure_reason(e)[0]
        for entry in op.args["entries"]:
            out.failed.append(SystemApplyFailure(
                name=name, short_name=short, step="schedules",
                reason=f"schedule '{entry.get('name')}': the post-create read failed ({reason})"))
        if not op.args["entries"]:
            # A re-read only: apply planned no schedule write, so the member
            # is applied; only the report's lines are lost (shown pending).
            out.warnings.append(
                f"'{name}': the template's schedules could not be read back after create "
                f"({reason}); they are listed as pending.")
            return
        out.member_failed.add(name)
        return
    out.schedules_reported.add(name)
    changes = out.extra_changes.setdefault(name, [])
    for action, change, error in _created_schedule_changes(op.args["entries"], rows):
        if error:
            out.failed.append(SystemApplyFailure(
                name=name, short_name=short, step="schedules",
                reason=f"{error[0]}: schedule '{action.name}': {error[1]}"))
            out.member_failed.add(name)
            continue
        if action.kind == "ambiguous":
            out.failed.append(SystemApplyFailure(
                name=name, short_name=short, step="schedules",
                reason=f"schedule_name_ambiguous: more than one schedule named '{action.name}'"))
            out.member_failed.add(name)
            continue
        if change is None:
            continue
        changes.append(change)
        if action.kind == "create":
            await attempt(name, short, "schedules", lambda a=action: db.create_schedule(
                agent_name=name, username=current_user.username,
                schedule_data=_build_schedule_create(a.entry)))
        elif action.kind == "update":
            await attempt(name, short, "schedules", lambda a=action: db.update_schedule(
                a.row.id, current_user.username, dict(a.fields)))


def _is_schedule_field(field_name: str) -> bool:
    return field_name == "schedules" or field_name.startswith("schedule:")


def _unread_schedule_changes(mp: ApplyMemberPlan, *, created: bool) -> List["SystemApplyChange"]:
    """A created member's schedules the executor never read back: its
    manifest entries, pending; and, only if the member exists, the line for
    the template's own (a member never created has none)."""
    op = next((o for o in mp.ops if o.kind == "created_schedules"), None)
    if op is None:
        return []
    return _pending_schedule_changes(op.args["entries"], op.args["re_read"] and created)


def _apply_report(plan: ApplyPlan, warnings: List[str], *, dry_run: bool, status: str,
                  outcome: Optional[ApplyOutcome] = None,
                  extra_blockers: Tuple = ()) -> "SystemApplyResponse":
    members = []
    for mp in plan.members.values():
        changes = list(mp.changes)
        restart = mp.restart_required
        applied = None
        if outcome is not None:
            # The real run reports what it actually did (P-D). The executor's
            # lines replace the plan's pending ones, and a created member's
            # schedule lines, which the plan only predicted
            # (trinity-enterprise#984); schedules it never read back are
            # listed pending instead.
            executed = outcome.extra_changes.get(mp.name)
            changes = [c for c in changes
                       if not (mp.creating and _is_schedule_field(c.field))
                       and not (executed is not None and c.code == "pending_template_resolution")]
            if mp.creating and mp.name not in outcome.schedules_reported:
                changes.extend(_unread_schedule_changes(mp, created=mp.name in outcome.created))
            changes.extend(executed or [])
            restart = outcome.restart_required.get(mp.name, restart)
            # #4130: nothing is planned or attempted for a declared-only member.
            applied = None if mp.verdict == "declared_only" else mp.name not in outcome.member_failed
        members.append(SystemApplyMember(
            name=mp.name, short_name=mp.short_name, verdict=mp.verdict, changes=changes,
            restart_required=restart, applied=applied, unobserved=list(mp.unobserved)))
    # #4130: a dry run (valid or invalid) shows the plan; a refused run adopted
    # and wrote nothing; a real run names only the system tags and the writes
    # that landed. `report` / `unobserved` stay plan counts.
    adopted, plan_warnings, summary = list(plan.adopted), list(plan.warnings), dict(plan.summary)
    if not dry_run and (outcome is not None or status == "refused"):
        landed = outcome.landed if outcome is not None else set()
        tags_landed = outcome.tags_landed if outcome is not None else set()
        adopted = [a for a in plan.adopted if (a.name, plan.system_name) in tags_landed]
        if plan.adoption_warning is not None:
            line = _adoption_line(plan.system_name, adopted, done=True)
            plan_warnings = [line if w is plan.adoption_warning else w for w in plan_warnings]
            plan_warnings = [w for w in plan_warnings if w is not None]
        from services.system_apply import summary as apply_summary
        summary = apply_summary.build(
            plan.members, landed=landed,
            extra_changes=outcome.extra_changes if outcome is not None else None,
            extras={g: {k: v for k, v in counts.items()
                        if k not in ("write", "report", "unobserved")}
                    for g, counts in plan.summary.items()})
    response = SystemApplyResponse(
        dry_run=dry_run,
        system_name=plan.system_name,
        status=status,
        members=members,
        drift=plan.drift,
        blockers=[*plan.blockers, *extra_blockers],
        prompt=plan.prompt,
        system_view=plan.system_view,
        failed=list(outcome.failed) if outcome else [],
        warnings=[*warnings, *plan_warnings, *(outcome.warnings if outcome else [])],
        adopted=adopted,
        summary=summary,
    )
    if outcome is not None:
        response._tags_written = list(outcome.tags_written)
        response._created = list(outcome.created)
        response._writes_ok = dict(outcome.writes_ok)
    return response


async def apply_manifest(
    manifest_yaml: str,
    current_user: User,
    request: Optional[Request] = None,
    *,
    dry_run: bool,
    create_agent_fn: Optional[Callable] = None,
    start_agent_fn: Optional[Callable] = None,
) -> "SystemApplyResponse":
    """Reconcile a live system to a manifest (trinity-enterprise#695).

    `parse_manifest` + `validate_manifest` (create's own, unchanged: every named
    400, `agents: {}` included) -> snapshot -> plan -> a dry run returns here
    -> blockers refuse with NO lock key written -> acquire the lock and start
    the lease keeper -> snapshot and plan again under it -> blockers refuse and
    release -> confirm ownership -> execute -> release.

    `dry_run` has no default here on purpose: the request model's `True` is the
    only default, so a caller cannot reach a real run by omission.
    """
    try:
        try:
            manifest = parse_manifest(manifest_yaml)
        except ManifestError as e:
            raise HTTPException(status_code=400, detail=f"{e.code}: {e}")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        try:
            warnings = validate_manifest(manifest)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        snapshot = await read_apply_snapshot(manifest, current_user)
        plan = resolve_apply_plan(manifest, snapshot)
        # #4889: a member that takes back a deleted agent's name says so.
        warnings = [*warnings, *(m.name_notice for m in snapshot.members.values()
                                 if m.name_notice)]
        if dry_run:
            return _apply_report(plan, warnings, dry_run=True,
                                 status="invalid" if plan.blockers else "valid")
        if plan.blockers:
            return _apply_report(plan, warnings, dry_run=False, status="refused")

        lock = SingleFlightLock(f"system_apply:{manifest.name}", APPLY_LOCK_TTL_SECONDS,
                                client=get_breaker_redis())
        issued_at = time.monotonic()
        if not lock.acquire():
            return _apply_report(plan, warnings, dry_run=False, status="refused",
                                 extra_blockers=(_lock_blocker(LeaseState.LOST, manifest.name),))
        if not lock.held:
            # `acquire()` failed OPEN (no Redis): apply never runs unlocked.
            return _apply_report(plan, warnings, dry_run=False, status="refused",
                                 extra_blockers=(_lock_blocker(LeaseState.DEGRADED, manifest.name),))

        lease = ApplyLeaseKeeper(lock, APPLY_LEASE_RENEW_SECONDS,
                                 ttl=APPLY_LOCK_TTL_SECONDS, issued_at=issued_at)
        lease.start()
        try:
            snapshot = await read_apply_snapshot(manifest, current_user)
            plan = resolve_apply_plan(manifest, snapshot)
            if plan.blockers:
                return _apply_report(plan, warnings, dry_run=False, status="refused")
            state = lease.confirm()
            if state is not LeaseState.OWNED:
                return _apply_report(plan, warnings, dry_run=False, status="refused",
                                     extra_blockers=(_lock_blocker(state, manifest.name),))
            outcome = await execute_apply_plan(
                plan, manifest, current_user, request,
                create_agent_fn or _default_create_agent_fn(),
                start_agent_fn or _default_start_agent_fn(),
                lease,
            )
        finally:
            await lease.stop()
            lock.release_if_owned()

        if not outcome.failed:
            status = "applied"
        elif outcome.succeeded == 0:
            status = "failed"
        else:
            status = "partial"
        return _apply_report(plan, warnings, dry_run=False, status=status, outcome=outcome)

    except HTTPException:
        raise
    except Exception as e:
        # #4284: the class name in the body, the scrubbed traceback in the log.
        logger.error("System apply failed: %s", masked_traceback(e))
        raise HTTPException(
            status_code=500,
            detail=f"Apply failed ({e.__class__.__name__} — details in backend logs)",
        )


def _lock_blocker(state: LeaseState, system_name: str) -> "SystemApplyBlocker":
    if state is LeaseState.LOST:
        return _apply_blocker(
            "apply_in_progress", None,
            f"Another apply of '{system_name}' holds the lock.",
            "Retry when it has finished.")
    return _apply_blocker(
        "apply_lock_unavailable", None,
        "The apply lock could not be taken (Redis is unreachable or errored).",
        "Retry when Redis is reachable; apply never runs without its lock.")
