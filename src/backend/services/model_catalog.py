"""The single source of truth for the selectable Claude-model catalog (#2086).

Before #2086 the same catalog was hand-maintained in three independent places
with no shared registry, so the copies drifted silently (the #1660 / #1662 class:
a shipping model missing from one list). The worst drift was asymmetric —
``PUBLIC_CHANNEL_MODELS`` is a *validation* set, so a model absent there is
rejected **422** on ``PUT /api/agents/{name}/public-channel-model`` (an owner
cannot select it even via the API), while the two frontend lists degraded quietly
(free-text still saved).

This module is now the ONE place the catalog is defined. Every consumer derives
its view by filtering:

  * ``PUBLIC_CHANNEL_MODELS`` (below) — the #894 server-validated allow-list for
    the per-agent public-channel override. ``settings_service`` re-exports it.
  * ``src/frontend/src/constants/modelCatalog.js`` — a GENERATED, checked-in JS
    mirror (do NOT edit it by hand; run ``python scripts/gen_model_catalog.py``).
    The ModelSelector picker derives ``PRESET_MODELS`` from it; the admin
    default-model dropdown filters it on ``adminDefaultSelectable``.

A ``tests/unit/`` guard (``test_2086_model_catalog_parity.py``) byte-matches the
committed JS against ``render_js()`` **and** structurally validates the parsed
records against this source, so a consumer edited without re-running codegen —
or a wrong-but-fresh ``render_js()`` — fails CI on every PR.

WHAT THE GUARD DOES NOT CATCH — the human control (#2086)
--------------------------------------------------------
The guard catches consumer-vs-source divergence. It does NOT catch
source-vs-reality staleness: when Anthropic ships a new model and nobody edits
this file, every list stays consistent and green while the new model is
unselectable everywhere (the exact bug class that created #2086). The control for
that is human, and it is a single-file edit:

    >>> When Anthropic ships a selectable Claude model, add one ModelEntry to
    >>> MODEL_CATALOG below and re-run ``python scripts/gen_model_catalog.py``.

That is the whole maintenance surface — one file, one script.

DELIBERATELY OUT OF SCOPE
-------------------------
* ``settings_service.PLATFORM_DEFAULT_MODEL_VALUE`` (#831) — the *actual* fleet
  default is a cost/latency POLICY choice, not catalog data. The ``recommended``
  flag below is pinned to it (the guard asserts they agree), but this module
  never decides the default.
* ``services/model_context.py`` (#1521) — the context-window map is prefix-based
  and vendored byte-identically into the agent image under Invariant #5. It is a
  separate registry; folding it in here would break the vendoring contract.

Stdlib-only leaf (Eng #5/#7): imports nothing from ``settings_service`` or
``database`` (both trigger ``init_database()`` at import), so the codegen script
and the parity test load it with zero DB dependency. Dependency direction is
one-way — ``settings_service`` imports this, never the reverse.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelEntry:
    """One selectable model and its policy dimensions.

    * ``public_channel`` — selectable as the #894 per-agent public-channel
      override (the ``PUBLIC_CHANNEL_MODELS`` validation set).
    * ``admin_default_selectable`` — offered in the admin fleet-default dropdown.
      Named to avoid colliding with ``PLATFORM_DEFAULT_MODEL_VALUE`` (which means
      the *actual* default). Haiku is deliberately public but NOT default-selectable
      (#1080: an admin must not be able to default the whole fleet to the cheap tier).
    * ``recommended`` — drives the admin dropdown's "(recommended)" marker. Exactly
      one entry carries it, and it is pinned to ``PLATFORM_DEFAULT_MODEL_VALUE``.
    * ``workspace`` / ``workspace_tier`` (ent#403) — offered in the **Workspace
      composer's** client-facing dropdown, and the plain-language primary text
      that option renders. A separate dimension rather than a reuse of ``note``,
      which is copy written for the operator picker: joining ``label — note``
      yields two options both leading with "Most capable", and one em-dash nested
      inside another. Same precedent as ``admin_default_selectable`` vs
      ``recommended`` — a new policy dimension on the same source, never a second
      hand-typed list.

    ⚠️ **This is a positional frozen dataclass** — every entry below passes its
    booleans positionally. A field inserted anywhere but LAST silently reassigns
    ``public_channel`` / ``admin_default_selectable`` / ``recommended`` on every
    entry, with no error. Append; set the new ones by keyword.
    """

    id: str
    label: str
    note: str
    public_channel: bool
    admin_default_selectable: bool
    recommended: bool
    workspace: bool = False
    workspace_tier: str = ""
    # #3012: the oldest Claude Code that accepts this id. An older CLI refuses it
    # with `[claude-code:unrecognized_model]` before any token is spent.
    # tests/unit/test_3012_claude_code_pin.py fails when this exceeds the
    # base image's pinned `CLAUDE_CODE_VERSION`, so adding a model that needs a
    # newer CLI forces the pin bump into the same PR. Empty = no known minimum.
    min_claude_code: str = ""


# The ordered catalog. Order is preserved into the picker and the admin dropdown.
# Model ids verified against the ``claude-api`` skill (do not state ids from
# memory): ``claude-opus-5-6`` is the current Opus tier, and ``claude-opus-5-5``
# and ``claude-opus-5`` are the prior point releases within it (still served,
# still selectable); ``claude-sonnet-5-6`` / ``claude-sonnet-5-5`` /
# ``claude-sonnet-5`` are the same three one tier down;
# ``claude-fable-5-2`` and ``claude-haiku-5-5`` are the current Fable and Haiku; the ``-5``
# family and ``claude-sonnet-4-6`` are current; ``opus-4-8/4-7/4-6`` are the
# prior Opus generation (legacy). The date-suffixed ids are kept verbatim.
#
# Canonical lineup (keep this comment as the bump-anchor):
#     https://platform.claude.com/docs/en/about-claude/models/overview
# Last synced: 2026-12-23 (#5403 — Claude Opus 5.6, Sonnet 5.6)
MODEL_CATALOG: tuple[ModelEntry, ...] = (
    # Current generation.
    ModelEntry(
        "claude-opus-5-6",
        "Claude Opus 5.6",
        "Most capable Opus (latest)",
        True,
        True,
        False,
        workspace=True,
        workspace_tier="Most capable",
        min_claude_code="2.1.354",
    ),
    # The prior point releases in the SAME tier — still served and still
    # selectable, so they keep public-channel and admin-default. Each lost only
    # the two things that became false when the next one shipped (#2987, then
    # #5403): the "(latest)" marker and the Workspace "Most capable" slot,
    # which is one option, not a list (ent#403). Opus 5.5 is still the default
    # model of a new agent (NEW_AGENT_DEFAULT_MODEL), which is a separate choice.
    ModelEntry(
        "claude-opus-5-5",
        "Claude Opus 5.5",
        "Most capable Opus (prior point release)",
        True,
        True,
        False,
        min_claude_code="2.1.280",
    ),
    ModelEntry(
        "claude-opus-5",
        "Claude Opus 5",
        "Most capable Opus (prior point release)",
        True,
        True,
        False,
    ),
    # #4528: the current Fable. Like every Fable it stays out of the Workspace
    # composer (ent#403), so it takes no `workspace` slot from anyone.
    ModelEntry(
        "claude-fable-5-2",
        "Claude Fable 5.2",
        "Most capable \u2014 longest tasks (latest)",
        True,
        True,
        False,
        min_claude_code="2.1.321",
    ),
    ModelEntry(
        "claude-fable-5-1",
        "Claude Fable 5.1",
        "Most capable \u2014 longest tasks (prior point release)",
        True,
        True,
        False,
    ),
    ModelEntry(
        "claude-fable-5",
        "Claude Fable 5",
        "Most capable \u2014 longest tasks",
        True,
        True,
        False,
    ),
    # #5403: the current Sonnet. It takes the tier's "(latest)" marker and the
    # Workspace "Balanced" slot (one option, not a list). It is NOT the fleet
    # default: `recommended` stays on Sonnet 5.5 with PLATFORM_DEFAULT_MODEL_VALUE.
    ModelEntry(
        "claude-sonnet-5-6",
        "Claude Sonnet 5.6",
        "Fast + smart, 1M context (latest)",
        True,
        True,
        False,
        workspace=True,
        workspace_tier="Balanced \u2014 fast and smart",
        min_claude_code="2.1.354",
    ),
    ModelEntry(
        "claude-sonnet-5-5",
        "Claude Sonnet 5.5",
        "Fast + smart, 1M context (prior point release)",
        True,
        True,
        True,  # the recommended fleet default (PLATFORM_DEFAULT_MODEL_VALUE, #4757)
        min_claude_code="2.1.284",
    ),
    # The older point release in the Sonnet tier (#4528) — the same treatment
    # Opus 5 got in #2987: still served, still selectable, without the
    # "(latest)" marker and the Workspace "Balanced" slot.
    ModelEntry(
        "claude-sonnet-5",
        "Claude Sonnet 5",
        "Fast + smart, 1M context (prior point release)",
        True,
        True,
        False,
    ),
    # Prior Opus generation — still selectable, relabelled Legacy (#2086).
    ModelEntry(
        "claude-opus-4-8", "Claude Opus 4.8", "Legacy (prior Opus)", True, True, False
    ),
    ModelEntry("claude-opus-4-7", "Claude Opus 4.7", "Legacy", True, True, False),
    ModelEntry("claude-opus-4-6", "Claude Opus 4.6", "Legacy", True, True, False),
    # The fleet default until #4757, and still the step-down default for an
    # agent whose Claude Code is too old for the current one
    # (OLD_CLI_DEFAULT_MODEL below). It needs no minimum CLI.
    ModelEntry(
        "claude-sonnet-4-6", "Claude Sonnet 4.6", "Fast + smart", True, True, False
    ),
    # Public-channel-selectable but NOT an admin default (#1080) — the rule is
    # about the cheap tier, so it holds for every Haiku. Haiku 5.5 (#4528) is the
    # current one and takes the Workspace "Fastest" slot, which is one option.
    ModelEntry(
        "claude-haiku-5-5",
        "Claude Haiku 5.5",
        "Fastest, cheapest (latest)",
        True,
        False,
        False,
        workspace=True,
        workspace_tier="Fastest",
        min_claude_code="2.1.293",
    ),
    ModelEntry(
        "claude-haiku-4-5-20251001",
        "Claude Haiku 4.5",
        "Fastest, cheapest (prior generation)",
        True,
        False,
        False,
    ),
    # Legacy, picker-only (neither public-channel nor admin-default).
    ModelEntry(
        "claude-opus-4-5-20251101", "Claude Opus 4.5", "Legacy", False, False, False
    ),
    ModelEntry(
        "claude-sonnet-4-5-20250929", "Claude Sonnet 4.5", "Legacy", False, False, False
    ),
)


# Import-time invariants — asserted only where genuinely load-bearing (Strategy
# #6): flags are otherwise independent (a "default-able but not public-channel"
# model is a coherent future entry a subset lattice would wrongly block). What is
# NOT independent: there must be exactly one recommendation, and you cannot
# recommend a model the admin cannot pick.
_recommended = [m for m in MODEL_CATALOG if m.recommended]
assert (
    len(_recommended) == 1
), f"exactly one MODEL_CATALOG entry must be recommended, found {len(_recommended)}"
assert _recommended[0].admin_default_selectable, (
    "the recommended model must be admin_default_selectable "
    "(you cannot recommend a model the admin cannot pick)"
)

# #4757: the platform-default rung for an agent whose Claude Code cannot be
# shown to run the configured default. The default moved to a model with a
# `min_claude_code`; an agent still on an older base image would otherwise
# start failing `model_unsupported` on every turn that names no model. This is
# the old default: it has no minimum, so every CLI the platform ever shipped
# accepts it, and it is admin-default-selectable, so it is a model the admin
# could have chosen anyway.
OLD_CLI_DEFAULT_MODEL = "claude-sonnet-4-6"
_old_cli_default = next(m for m in MODEL_CATALOG if m.id == OLD_CLI_DEFAULT_MODEL)
assert _old_cli_default.min_claude_code == "" and _old_cli_default.admin_default_selectable, (
    "OLD_CLI_DEFAULT_MODEL must need no minimum Claude Code and be admin-default-selectable"
)

_CLI_VERSION_RX = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def claude_code_can_run(model_id: str | None, cli_version: str | None) -> bool:
    """Can a Claude Code at ``cli_version`` run ``model_id`` (#4757)?

    A model with no recorded ``min_claude_code`` (or one outside the catalog,
    e.g. an alias or a ``[1m]`` id) is runnable by any CLI. Otherwise the CLI
    must be at least that version; an absent or unparseable version is NOT
    proof, so it answers False — the caller steps down rather than guess.
    """
    entry = next((m for m in MODEL_CATALOG if m.id == model_id), None)
    if entry is None or not entry.min_claude_code:
        return True
    have = _CLI_VERSION_RX.match((cli_version or "").strip())
    if have is None:
        return False
    need = tuple(int(p) for p in entry.min_claude_code.split("."))
    return tuple(int(g) for g in have.groups()) >= need


# ent#403: the Workspace dimension IS a subset lattice, unlike the two above.
# The Workspace turn route validates against WORKSPACE_MODELS, and the value it
# accepts is resolved through the same #894 ladder the operator route writes —
# so a workspace-only model would be accepted at the composer and refused by
# `is_valid_public_channel_model` wherever the two meet. Build failure, not a
# runtime surprise.
assert all(m.public_channel for m in MODEL_CATALOG if m.workspace), (
    "a workspace-selectable model must also be public-channel-selectable — the "
    "Workspace must never accept a model the #894 operator route would 422"
)
assert all(m.workspace_tier for m in MODEL_CATALOG if m.workspace), (
    "a workspace-selectable model needs its plain-language tier — the option "
    "would render blank"
)


# The #894 server-validated allow-list. Consumers keep importing it from
# ``settings_service`` (which re-exports); this is the definition.
PUBLIC_CHANNEL_MODELS = frozenset(m.id for m in MODEL_CATALOG if m.public_channel)

# ent#403: the Workspace composer's closed allow-list. This is the SECURITY
# control on `PortalChatRequest.model`, not a nicety — the value reaches the
# agent as a `--model` argv element, so it is validated against a closed set,
# never a regex and never a prefix check. Asserted above to be a subset of
# PUBLIC_CHANNEL_MODELS.
WORKSPACE_MODELS = frozenset(m.id for m in MODEL_CATALOG if m.workspace)


# #2796: the OPERATOR-surface gate. Same destination as WORKSPACE_MODELS above —
# the value ends up as a `--model` argv element — but a different principal and
# therefore a different rule, so read the two together.
#
# This is NOT a second catalog and NOT a second policy invented here: it is the
# rule the agent runtime already applies to its own `PUT /api/model`
# (docker/base-image/agent_server/routers/chat.py: a short alias, or a
# vendor-prefixed id), lifted to the request boundary. Until #2796 the operator
# routes applied it NOWHERE, so `model="admin"` travelled from the request body
# to the runtime and came back as `unrecognized_model` with exit code 1 and no
# output — a total failure whose message names no field.
#
# Why not the closed set used for the Workspace: that set is 3 of the 11 ids in
# this file, and the operator picker documents free-text passthrough (see
# _GENERATED_HEADER below and ModelSelector.vue) — the `[1m]` extended-context
# suffix and any newly-shipped id must keep working without a catalog bump.
# A closed set here would refuse ids this very file ships. The shape gate keeps
# that open door while still refusing a value that cannot name a model, and it
# closes argv smuggling in passing: a leading `-` matches no family.
#
# The families are MIRRORED from `services/model_context.py`'s
# `_FAMILY_PREFIX_WINDOWS`, which is already the platform's answer to "is this id
# one we recognise?" — a miss there logs `unrecognized model id`. Mirrored and
# not imported, for two reasons the codebase already states: `model_context` is
# vendored byte-identically into the agent image (Invariant #5), and this module
# is a stdlib-only leaf whose docstring keeps that registry deliberately out of
# scope. Drift is a build failure, not a silent divergence —
# `test_2796_gate_covers_every_family_model_context_knows` asserts the two agree,
# so a newly supported runtime is one edit here away from being dispatchable.
#
# Matching follows `model_context`: case-folded, prefix (not exact), so
# `gpt-5.1-codex`, `claude-sonnet-4-6[1m]` and a bare `sonnet` all pass.
_MODEL_FAMILY_PREFIXES: tuple[str, ...] = (
    "claude", "gemini", "gpt-", "codex", "opus", "sonnet", "haiku", "fable",
)


# Abilityai/lilu#652: OpenCode's `-m` takes `provider/model`, never a bare id, so
# none of the families above can name a model for it and every per-request
# override 422'd here. A TWIN of `agent_service/helpers.py::_OPENCODE_MODEL_RE`
# (create-time) and of the agent image's `opencode_runtime._PROVIDER_MODEL_RE`
# (turn-time) — mirrored, not imported, because this module is a stdlib-only
# leaf. `test_lilu652_*` asserts the three patterns are byte-identical.
_OPENCODE_MODEL_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][\w./:@+-]*$"
)


class InvalidModelError(ValueError):
    """A caller-supplied model id that cannot name a model (#2796).

    A ``ValueError`` subclass, not an ``HTTPException``: this module is a
    stdlib-only leaf (see the module docstring) and the router owns the mapping
    onto HTTP.
    """


def validate_dispatch_model(raw: str | None, runtime: str | None = None) -> str | None:
    """Normalise and shape-check a caller-supplied model id for a dispatch.

    Order matches ``client_portal.service.validate_requested_model`` and is
    load-bearing for the same reason: **normalise blank FIRST**, because the
    picker's default option submits ``""``, so ``""``, whitespace and an omitted
    field all mean *inherit the platform default* rather than *invalid*.

    Args:
        raw: The model id as the caller sent it, or ``None``.
        runtime: The target agent's runtime (``trinity.agent-runtime`` label),
            or ``None`` for the Claude/Gemini/Codex family gate. ``opencode``
            accepts ``provider/model`` ONLY (Abilityai/lilu#652): a bare id is
            what the agent refuses one spawn later, so it is refused here,
            where the error can name it.

    Returns:
        The stripped id, or ``None`` to inherit. The value is never rewritten
        beyond stripping — an id is passed to the runtime as the caller typed it.

    Raises:
        InvalidModelError: The value cannot name a model. The caller answers 422
            naming it, which is the whole point: an unrecognised model must be a
            legible refusal at the boundary, not an opaque agent-side death.
    """
    model = (raw or "").strip() or None
    if model is None:
        return None
    # Bounded before it is echoed. The field is deliberately unbounded at the
    # payload layer, so without this an authenticated caller could have a
    # megabyte-long value reflected verbatim into the error body — the same
    # reasoning, and the same 64-char cut, as the ent#403 Workspace refusal.
    shown = model if len(model) <= 64 else model[:64] + "…"
    if runtime == "opencode":
        if _OPENCODE_MODEL_RE.match(model):
            return model
        raise InvalidModelError(
            f"'{shown}' is not an OpenCode model id. OpenCode agents take "
            f"'provider/model', such as 'ollama/qwen3.6:27b' or "
            f"'anthropic/claude-sonnet-5'."
        )
    if model.lower().startswith(_MODEL_FAMILY_PREFIXES):
        return model
    raise InvalidModelError(
        f"'{shown}' is not a model id. Use a short alias (sonnet, opus, haiku, "
        f"fable) or a full id such as '{_recommended[0].id}'."
    )


# ent#1202: the short aliases Claude Code itself accepts, with their 1M-context
# forms. Mirrors the agent server's own accepted set
# (`docker/base-image/agent_server/routers/chat.py`, `valid_aliases`).
CLAUDE_CODE_ALIASES = frozenset(
    a + suffix
    for a in ("sonnet", "opus", "haiku", "fable")
    for suffix in ("", "[1m]")
)

_CATALOG_IDS = frozenset(m.id for m in MODEL_CATALOG)

# Families that name another runtime's models (mirrors `_MODEL_FAMILY_PREFIXES`).
_NON_CLAUDE_PREFIXES: tuple[str, ...] = ("gemini", "gpt-", "codex")


def unrunnable_reason(model: str | None, runtime: str | None) -> str | None:
    """Why this instance cannot run ``model`` as an agent's own model, or None.

    ent#1202. An allowlist, because the value is author-controlled and would
    reach the CLI's ``--model`` argument: on a Claude Code agent only a catalog
    id or a Claude Code alias is runnable.

    Returns:
        ``None`` (runnable, or blank), ``"runtime_mismatch"`` (another
        runtime's model on this agent, or a Claude model on a non-Claude
        agent) or ``"not_in_catalog"`` (anything else on a Claude Code agent).
        A non-Claude agent's own ids are not judged here.
    """
    value = (model or "").strip()
    if not value:
        return None
    is_claude = value in _CATALOG_IDS or value in CLAUDE_CODE_ALIASES
    if (runtime or "claude-code") != "claude-code":
        return "runtime_mismatch" if (is_claude or value.lower().startswith("claude")) else None
    if is_claude:
        return None
    if value.lower().startswith(_NON_CLAUDE_PREFIXES):
        return "runtime_mismatch"
    return "not_in_catalog"


# snake_case source field -> camelCase JS key. Applied when building the emitted
# records so the JS is a deliberate mirror, not a trivial ``asdict()`` dump.
_JS_KEY_MAP: tuple[tuple[str, str], ...] = (
    ("id", "id"),
    ("label", "label"),
    ("note", "note"),
    ("public_channel", "publicChannel"),
    ("admin_default_selectable", "adminDefaultSelectable"),
    ("recommended", "recommended"),
    # ent#403 — APPENDED, like the dataclass fields. The parity test's
    # `_expected_records` hard-codes this key set and asserts equality, so a new
    # pair here is a two-file change by construction.
    ("workspace", "workspace"),
    ("workspace_tier", "workspaceTier"),
)

_GENERATED_HEADER = (
    "/* eslint-disable */\n"
    "// prettier-ignore\n"
    "// GENERATED by scripts/gen_model_catalog.py — DO NOT EDIT.\n"
    "// Edit src/backend/services/model_catalog.py and re-run the script.\n"
    "//\n"
    "// The `[1m]` extended-context suffix (e.g. 'claude-sonnet-4-6[1m]') and any\n"
    "// other free-text model id are accepted by ModelSelector.vue via its onInput\n"
    "// passthrough — a preset here is only a picker suggestion, never a hard gate.\n"
)


def render_js() -> str:
    """Emit the frontend ``modelCatalog.js`` as a byte-deterministic string.

    Determinism contract (#2086, mandatory — the parity test byte-matches this):
      * The array is serialized via ``json.dumps(..., ensure_ascii=False,
        indent=2)`` — deterministic quoting/escaping, and ``ensure_ascii=False``
        keeps the raw UTF-8 em-dash in labels/notes (matching the ``voices.js``
        idiom). JSON is a subset of JS object-literal syntax, so
        ``export const MODEL_CATALOG = <json>`` is valid JS.
      * U+2028 / U+2029 are escaped to their ``\\u`` forms — valid JSON, but
        illegal raw in pre-ES2019 JS string literals (defensive; no current
        label contains them).
      * Exactly one trailing newline; LF line endings (paired with a
        ``.gitattributes`` ``eol=lf`` entry so an autocrlf contributor's regen
        still byte-matches CI).

    ``render_js`` lives here (not in ``scripts/``) so the CLI script and the
    parity test share one importable renderer with no ``sys.path`` hack.
    """
    records = [
        {js_key: getattr(entry, field) for field, js_key in _JS_KEY_MAP}
        for entry in MODEL_CATALOG
    ]
    body = json.dumps(records, ensure_ascii=False, indent=2)
    # U+2028 LINE SEPARATOR / U+2029 PARAGRAPH SEPARATOR are legal in JSON but
    # break pre-ES2019 JS string literals if left raw.
    body = body.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return f"{_GENERATED_HEADER}\nexport const MODEL_CATALOG = {body};\n"
