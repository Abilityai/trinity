#!/usr/bin/env python3
"""Merge the baseline guardrails config with per-agent overrides and write
the result to /opt/trinity/guardrails-runtime.json (root-owned, 0444).

Invoked by startup.sh via sudo so the agent user cannot rewrite the runtime
config after startup. Per-agent overrides come from the AGENT_GUARDRAILS env
var (a JSON string set by the backend when creating the container).

Only a small, well-defined set of fields can be overridden — regex lists and
the credential scanner are NOT overridable from env.
"""
import json
import os
import re
import sys

BASELINE_PATH = "/opt/trinity/guardrails-baseline.json"
RUNTIME_PATH = "/opt/trinity/guardrails-runtime.json"

OVERRIDABLE_NUMBERS = {"max_turns_chat", "max_turns_task", "execution_timeout_sec"}
OVERRIDABLE_STRING_LISTS = {"extra_bash_deny", "extra_path_deny", "disallowed_tools"}
# trinity-enterprise#1637: must equal `command_allow_list.LIST_PATH` (unit-tested).
ALLOW_LIST_PATH = "/opt/trinity/command-allow-list.json"
# trinity-enterprise#1636: must equal `denied_access.LIST_PATH` (unit-tested).
DENIED_LIST_PATH = "/opt/trinity/denied-access.json"
HOOKS_DIR = "/opt/trinity/hooks"
MAX_STRING_LEN = 256
MAX_LIST_LEN = 50
# ent#1597 (F2): key prefixes the platform names in the container env, the
# same list and rule the agent server's response sanitizer reads
# (`utils/credential_sanitizer.py`). Read here, as root at boot, because the
# output scanner runs under `env -i`; the agent cannot change the container env
# or this file. Never taken from AGENT_GUARDRAILS.
EXTRA_SECRET_PREFIXES_ENV = "TRINITY_EXTRA_SECRET_PREFIXES"
_EXTRA_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,31}")


def _sanitise_string_list(value) -> list:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:MAX_LIST_LEN]:
        if isinstance(item, str) and item and len(item) <= MAX_STRING_LEN:
            out.append(item)
    return out


def _extra_secret_prefixes(raw) -> list:
    """The valid prefixes in a comma-separated list, in order; a blank or
    too-short prefix would redact ordinary text, so it is dropped."""
    out = []
    for prefix in (raw or "").split(","):
        prefix = prefix.strip()
        if _EXTRA_PREFIX_RE.fullmatch(prefix) and prefix not in out:
            out.append(prefix)
    return out


def _sanitise_number(value, minimum: int, maximum: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return max(minimum, min(maximum, n))


def seed_allowed_commands(override) -> None:
    """Put the owner's allowed commands in place before the agent takes a turn
    (trinity-enterprise#1637).

    The backend writes the list file into a running container on every save.
    A new container has none, and until one exists the folders an allowed
    command runs from are not locked, so the list this container was created
    with is written here, at boot. Only when the file is absent: a container
    that kept its file holds what the backend last wrote, which may be newer
    than this env. The guard runs nothing from a list whose revision is not the
    platform's, so an old one can only refuse."""
    if os.path.exists(ALLOW_LIST_PATH):
        return
    try:
        sys.path.insert(0, HOOKS_DIR)
        import command_allow_list as acl
        held = override.get(acl.CONFIG_KEY)
        if isinstance(held, dict):
            acl.write(held, ALLOW_LIST_PATH)
    except Exception as e:  # noqa: BLE001 - no file: the guard allows no command
        print(f"guardrails: allowed commands not written: {e}", file=sys.stderr)


def seed_denied_access(override) -> None:
    """Put the files and tools the owner keeps for themselves in place, the same
    way and for the same reason (trinity-enterprise#1636). A value of the wrong
    shape leaves no file: the platform then names a revision this container does
    not hold, and a turn that is not the owner's does not start."""
    if os.path.exists(DENIED_LIST_PATH):
        return
    try:
        sys.path.insert(0, HOOKS_DIR)
        import denied_access as rules
        held = override.get(rules.CONFIG_KEY)
        if held is not None and not rules.write(held, DENIED_LIST_PATH)["written"]:
            print("guardrails: the owner's own files and tools were not written", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - no file: a bound turn does not start
        print(f"guardrails: the owner's own files and tools were not written: {e}", file=sys.stderr)


def main() -> int:
    raw = os.environ.get("AGENT_GUARDRAILS", "").strip()
    override = {}
    if raw:
        try:
            override = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"guardrails: ignoring malformed AGENT_GUARDRAILS: {e}", file=sys.stderr)
            override = {}
    # trinity-enterprise#1637: first, and whatever becomes of the baseline
    # below: without this file the listed folders are not locked in the agent.
    if isinstance(override, dict):
        seed_allowed_commands(override)
        seed_denied_access(override)

    try:
        with open(BASELINE_PATH) as f:
            config = json.load(f)
    except (IOError, json.JSONDecodeError) as e:
        print(f"guardrails: cannot load baseline: {e}", file=sys.stderr)
        return 1

    if raw:
        if isinstance(override, dict):
            if "max_turns_chat" in override:
                config["max_turns_chat"] = _sanitise_number(override["max_turns_chat"], 1, 500)
            if "max_turns_task" in override:
                config["max_turns_task"] = _sanitise_number(override["max_turns_task"], 1, 500)
            if "execution_timeout_sec" in override:
                config["execution_timeout_sec"] = _sanitise_number(
                    override["execution_timeout_sec"], 60, 7200
                )
            for field in OVERRIDABLE_STRING_LISTS:
                if field in override:
                    config[field] = _sanitise_string_list(override[field])

    prefixes = _extra_secret_prefixes(os.environ.get(EXTRA_SECRET_PREFIXES_ENV))
    if prefixes:
        config["extra_secret_prefixes"] = prefixes
    else:
        config.pop("extra_secret_prefixes", None)

    os.makedirs(os.path.dirname(RUNTIME_PATH), exist_ok=True)
    tmp_path = RUNTIME_PATH + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(config, f, indent=2)
    os.chmod(tmp_path, 0o444)
    os.replace(tmp_path, RUNTIME_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
