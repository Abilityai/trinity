"""
Shared auth-class failure classifier (SUB-003 decision on the backend; log-labelling on the
scheduler). CANONICAL SOURCE: src/backend/services/failure_classifier.py. The src/scheduler/
copy is a byte-identical vendored mirror — edit the backend copy and regenerate the mirror;
byte-identity is enforced by tests/unit/test_904_sigkill_no_false_auth.py::TestBackendSchedulerParity.
"""

import re

# Substrings that indicate an auth-class subscription failure.
AUTH_INDICATORS = [
    "credit balance",
    "unauthorized",
    "authentication",
    "credentials",
    "forbidden",
    "401",
    "403",
    "oauth",
    "token expired",
    "not authenticated",
]

# #904: unambiguous signal-kill / OOM / timeout markers. When the error
# message contains any of these we short-circuit `is_auth_failure` to
# False even if an AUTH_INDICATOR also happens to match — a SIGKILL is
# evidence the subprocess died from outside, not from a real auth
# response on the wire, and triggering SUB-003 burns the 2h skip-list
# slot for the alternative subscription without fixing anything.
NON_AUTH_KILL_MARKERS = [
    "sigkill",
    "sigterm",
    "sigint",
    "exit code -9",
    "exit code -15",
    "exit code -2",
    "exit code 137",   # 128 + 9 (shell-encoded SIGKILL)
    "exit code 143",   # 128 + 15 (shell-encoded SIGTERM)
    "exit code 130",   # 128 + 2 (shell-encoded SIGINT)
    "terminated by",
    "killed by",
    "out of memory",
    "oom",
    "memory cgroup",
]


# #3012: Claude Code refusing the requested model — a CLI too old for the id, or
# an id the API does not know. No subscription can fix it, so it must never
# drive a SUB-003 switch or the API-key fallback. Current agent images answer
# 400 with `error_code: "model_unsupported"`; these literals are the fallback for
# images that still answer 503 with the raw text. Each one is copied from the
# producer (agent_server/services/error_classifier.py, or the CLI output quoted
# there); parity is pinned by tests/unit/test_3012_model_rejection.py.
MODEL_REJECTION_MARKERS = [
    "[claude-code:unrecognized_model]",
    "does not support this model",
    "model unsupported:",
]


def is_model_rejection(error_message: str) -> bool:
    """Return True if `error_message` is Claude Code refusing the model (#3012)."""
    if not error_message:
        return False
    error_lower = error_message.lower()
    return any(marker in error_lower for marker in MODEL_REJECTION_MARKERS)


# #3470: agent-server 503s that are about the CONTAINER, not the credential.
# `classify_switch_failure` reads a bare 503 as "auth" (#285 — the agent's own
# zero-token heuristic answers 503 for a refused credential), so without this
# list a broken container would walk one interactive turn across every
# subscription AND the platform key, recording an auth refusal against each —
# the whole pool skip-listed for 2h by one agent that could not spawn Claude
# at all. Literals pinned against the agent-server source by
# tests/unit/test_3470_subscription_walk.py (same shape as the #3012 parity).
CONTAINER_FAULT_MARKERS = [
    "claude code is not available in this container",
    "permission bypass failed",
]


def is_container_fault(error_message: str) -> bool:
    """Return True if `error_message` is the agent server saying the container
    cannot run Claude at all — no credential can fix it, so SUB-003 must not
    switch on it (#3470)."""
    if not error_message:
        return False
    error_lower = error_message.lower()
    return any(marker in error_lower for marker in CONTAINER_FAULT_MARKERS)


# #3984: the agent's turn-limit answer (422). Its text carries the CLI's turn
# count, so at a cap of 401 or 403 the bare "401" / "403" AUTH_INDICATORS
# matched and SUB-003 walked a turn that only hit the cap its owner or caller
# chose. Keyed on the agent's own prefix (headless_executor.py, #361) and
# anchored at the start, so an auth error that merely mentions the words is
# still auth. Pinned against the producer by
# tests/unit/test_3984_3849_not_a_credential_failure.py.
TURN_LIMIT_MARKERS = [
    "task exceeded turn limit:",
]


def is_turn_limit(error_message: str) -> bool:
    """Return True if `error_message` is the agent's turn-limit answer (#3984)."""
    if not error_message:
        return False
    error_lower = error_message.lstrip().lower()
    return any(error_lower.startswith(marker) for marker in TURN_LIMIT_MARKERS)


# #3849: the API refusing a prompt longer than the context window. Zero tokens
# and exit 1, so the agent answers 503 — read as auth, and the same oversized
# prompt went out once per subscription and once on the platform key. The
# literal is the API's own sentence; Trinity does not author it.
PROMPT_LENGTH_MARKERS = [
    "prompt is too long",
    # #4258: the in-run variant. Claude Code gives up when every compact
    # refills the context within a few turns. The run spent real tokens, but
    # no credential changes the context window either. The CLI's sentence.
    "autocompact is thrashing",
]

# #4123: the agent's own auth answer (headless_executor.py, #285). It quotes the
# stderr line that tripped it, so when that one line also said "prompt is too
# long" the sentence stopped a genuine auth walk. Anchored at the start, after an
# optional `[code] ` tag (a pull row stores `[auth] <text>`). Pinned against the
# producer by tests/unit/test_4123_auth_prefix_wins.py.
AGENT_AUTH_FAILURE_PREFIXES = [
    "authentication failure:",
]


_CODE_TAG = re.compile(r"\[[a-z_]+\]\s*")


def _is_agent_auth_answer(error_lower: str) -> bool:
    text = error_lower.lstrip()
    tag = _CODE_TAG.match(text)
    if tag:
        text = text[tag.end():]
    return any(text.startswith(prefix) for prefix in AGENT_AUTH_FAILURE_PREFIXES)


# trinity-enterprise#978: the agent could not ask the platform whose turn it
# is, so the turn did not start. A current image answers 502 typed
# `turn_check_unavailable`; an older one answered 503 with this sentence, and a
# 503 read as auth. No credential changes it. The agent's own words
# (`turn_scope.COULD_NOT_CHECK`), anchored at the start after an optional
# `[code] ` tag, so an error that merely quotes them keeps its class. Pinned
# against the producer by tests/unit/test_ent978_typed_refusals_and_owner_names.py.
TURN_CHECK_UNAVAILABLE_MARKERS = [
    "trinity could not be reached to check whose turn this is",
]


def is_turn_check_unavailable(error_message: str) -> bool:
    """Return True if `error_message` is the agent's "could not check whose
    turn this is" answer (trinity-enterprise#978)."""
    if not error_message:
        return False
    text = error_message.lower().lstrip()
    tag = _CODE_TAG.match(text)
    if tag:
        text = text[tag.end():]
    return any(text.startswith(marker) for marker in TURN_CHECK_UNAVAILABLE_MARKERS)


# trinity-enterprise#1597: a managed model source refused the call (a level off
# the plan, a spent allowance, a busy caller, the source unreachable). The agent
# answers 400 typed `model_source_refused` with "Model source refused the call
# (<status>, <code>): <sentence>", and the platform stores it as
# "[model_source_refused] <sentence>". The sentence is a person's and may carry
# any auth word, so the class is read from the tag or the agent's own prefix,
# anchored at the start (after an optional `[code] ` tag), never from the words.
MODEL_SOURCE_REFUSED_TAG = "[model_source_refused]"
MODEL_SOURCE_REFUSAL_PREFIXES = [
    "model source refused the call",
]


def is_model_source_refusal(error_message: str) -> bool:
    """Return True if `error_message` is a managed model source's refusal
    (trinity-enterprise#1597) — never a subscription's or a key's fault."""
    if not error_message:
        return False
    text = error_message.lower().lstrip()
    if text.startswith(MODEL_SOURCE_REFUSED_TAG):
        return True
    tag = _CODE_TAG.match(text)
    if tag:
        text = text[tag.end():]
    return any(text.startswith(prefix) for prefix in MODEL_SOURCE_REFUSAL_PREFIXES)


def is_prompt_too_long(error_message: str) -> bool:
    """Return True if `error_message` is the API rejecting the prompt's length
    — no credential can fix it, so SUB-003 must not switch on it (#3849). The
    agent's own auth answer wins over the sentence (#4123)."""
    if not error_message:
        return False
    error_lower = error_message.lower()
    if _is_agent_auth_answer(error_lower):
        return False
    return any(marker in error_lower for marker in PROMPT_LENGTH_MARKERS)


def is_auth_failure(error_message: str) -> bool:
    """Return True if `error_message` contains any AUTH_INDICATORS substring
    AND is not a signal-kill / OOM / timeout (#904), a model rejection
    (#3012), a turn-limit answer (#3984) or a prompt-length rejection (#3849)."""
    if not error_message:
        return False
    error_lower = error_message.lower()
    if any(marker in error_lower for marker in NON_AUTH_KILL_MARKERS):
        return False
    if is_model_rejection(error_message):
        return False
    if is_model_source_refusal(error_message):
        return False
    if is_turn_limit(error_message) or is_prompt_too_long(error_message):
        return False
    return any(ind in error_lower for ind in AUTH_INDICATORS)
