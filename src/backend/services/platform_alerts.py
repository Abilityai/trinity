"""Platform alerts: one pending row per subject (#3246).

A platform-raised alert describes a CONDITION ("this subscription is near its
limit", "this agent's circuit is dormant"). The operator queue used to store
each reading of it as a separate MESSAGE, so a new reading filed a new pending
row and nothing ended the old ones. This module is the one place that knows
what a platform alert is about: its SUBJECT, `"<kind>:<key>"`, which the
database can see and which carries at most one pending row.

This file is the **leaf**: the kind registry, the key belt, the derivation of a
subject from a pre-#3246 row's `request_id` (+ context), and the pure upgrade
sweep planner. It is **stdlib-only at module level** — both migration tracks
(`db/migrations.py`, loaded by file path in `test_schema_parity.py`, and the
Alembic revision) import it, and so does `operator_queue_service`, which
`ask_service` imports. A module-level import of the service graph here would
close that ring (#3246 plan, E1/E2). Anything that needs the database imports
it inside the function.

Lifetimes (T4): a kind declares one of three classes —
  * ``LIFETIME_DEFAULT`` — 14 days from the last reading, env
    ``OPERATOR_PLATFORM_ALERT_LIFETIME_DAYS``;
  * ``LIFETIME_NET`` — a fixed 30 days, for edge-triggered kinds that have a
    clear hook, where expiry is only a net against a clear lost to a crash;
  * ``None`` — a person must act; the row never expires on its own.

Snooze (T5, operator ruling 2026-10-05): after a person ends an alert, a new
reading of the same subject files nothing for 7 days (env
``OPERATOR_PLATFORM_ALERT_SNOOZE_DAYS``) unless it raises the priority,
changes one of the kind's ``material_keys``, or is worse by the kind's
``escalates`` rule. The window is read here so the sweep and the seam agree
on it.
"""
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Lifetime and snooze
# ---------------------------------------------------------------------------

LIFETIME_DEFAULT = "default"
LIFETIME_NET = "net"
_LIFETIME_CLASSES = (LIFETIME_DEFAULT, LIFETIME_NET, None)

DEFAULT_LIFETIME_DAYS = 14
LIFETIME_ENV = "OPERATOR_PLATFORM_ALERT_LIFETIME_DAYS"
NET_LIFETIME_DAYS = 30

DEFAULT_SNOOZE_DAYS = 7
SNOOZE_ENV = "OPERATOR_PLATFORM_ALERT_SNOOZE_DAYS"

# #4962: the ops setting for re-announcing an open alert that keeps recurring.
RENOTIFY_SETTING = "platform_alert_renotify_hours"
DEFAULT_RENOTIFY_HOURS = 6


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        value = 0
    if value < 1:
        logger.warning(
            "[platform_alerts] %s=%r is not a positive whole number of days; "
            "using the default %d", name, raw, default,
        )
        return default
    return value


def default_lifetime_days() -> int:
    """The default lifetime in days (env knob; bad value → default + WARNING)."""
    return _positive_int_env(LIFETIME_ENV, DEFAULT_LIFETIME_DAYS)


def snooze_window() -> timedelta:
    """How long a person's ending of an alert silences new readings of it."""
    return timedelta(days=_positive_int_env(SNOOZE_ENV, DEFAULT_SNOOZE_DAYS))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

CLEARS_HOOK = "hook"              # the emitter ends the row when the condition clears
CLEARS_LIFETIME_ONLY = "lifetime_only"  # nothing observes the clear; the lifetime ends it
CLEARS_PERSON = "person"          # a person must act on it
_CLEARS = (CLEARS_HOOK, CLEARS_LIFETIME_ONLY, CLEARS_PERSON)


@dataclass(frozen=True)
class Kind:
    """One kind of platform alert.

    ``prefix`` is the request-id prefix its rows carry; it must fall under a
    platform-reserved prefix (`operator_queue_service.reserved_id_prefixes()`
    — the OSS literal, plus whatever an external emitter reserved through
    `reserve_id_prefix`) so an agent cannot mint a row into it. ``register``
    enforces that; a builtin below is covered by the literal. Kinds may share a
    prefix (two conditions under one family) — they then share a lifetime
    class. ``event`` kinds have no subject: every observation is its own row.

    ``escalates(new_context, ended_context)`` (#4048) is a kind's own "this
    reading is worse" rule: True breaks a person's snooze. Unlike a material
    key it is one-directional, so a same-or-better reading stays snoozed.
    """

    name: str
    prefix: str
    lifetime: Optional[str]
    clears: str
    budgeted_type: Optional[str] = None
    row_type: Optional[str] = None  # #3254 D2: the row `type`, when not `alert` / budgeted_type
    material_keys: Tuple[str, ...] = ()
    event: bool = False
    escalates: Optional[Callable[[Mapping, Mapping], bool]] = None
    # #3254 (D11): a person's ending of the subject is final, not a 7-day
    # snooze: a later reading files nothing unless its priority rose or a
    # material key changed. For a condition that keeps reading true after a
    # person resolved it, because the platform cannot see the resolution.
    person_ending_is_final: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.name or ""):
            raise ValueError(f"kind name must be lower_snake: {self.name!r}")
        if not self.prefix or not self.prefix.endswith(("-", "_")):
            raise ValueError(f"kind {self.name}: prefix must end in '-' or '_'")
        if self.lifetime not in _LIFETIME_CLASSES:
            raise ValueError(f"kind {self.name}: unknown lifetime class {self.lifetime!r}")
        if self.clears not in _CLEARS:
            raise ValueError(f"kind {self.name}: unknown clears {self.clears!r}")
        if (self.row_type is not None and self.budgeted_type is not None
                and self.row_type != self.budgeted_type):
            # The #1677 budget counts pending rows BY TYPE: a kind writing one
            # type while capped under another would never meet its cap.
            raise ValueError(f"kind {self.name}: row_type {self.row_type!r} differs from "
                             f"budgeted_type {self.budgeted_type!r}")


def _count(context: Mapping, key: str) -> int:
    value = context.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _orphans_at_least_doubled(new: Mapping, old: Mapping) -> bool:
    """#4048: a reconcile refusal is worse once its orphan count at least
    doubles. Any rise would re-file on every small change and defeat the
    snooze; a refusal that grew from 25 to 400 orphans must not."""
    return _count(new, "orphan_count") >= 2 * max(_count(old, "orphan_count"), 1)


def _a_new_agent_failed(new: Mapping, old: Mapping) -> bool:
    """#4048: a fleet re-inject is worse when an agent fails that the ended
    reading did not name. The same agents still failing, or fewer, is not."""
    def agents(context):
        value = context.get("agents")
        return {a for a in value if isinstance(a, str)} if isinstance(value, list) else set()
    return bool(agents(new) - agents(old))


# Prefixes whose emitter lives outside this repository (the enterprise
# submodule). The sweep never touches them; the emitter registers its kind
# through `register(...)` from its own package.
EXTERNAL_PREFIXES = frozenset({"role-drift-"})

_D, _N = LIFETIME_DEFAULT, LIFETIME_NET

_BUILTIN_KINDS = (
    # -- the four families #3246 names ------------------------------------
    Kind("subscription_headroom", "sub-headroom-", _D, CLEARS_HOOK, material_keys=("tier",)),
    Kind("skills_legacy_adoption", "skills-legacy-adoption-", _D, CLEARS_HOOK),
    Kind("base_image_stale", "base-image-stale-", _N, CLEARS_HOOK),
    Kind("system_agent_start_failed", "base-image-stale-start-", _N, CLEARS_HOOK),
    Kind("system_agent_pull_drift", "base-image-stale-pull-", _N, CLEARS_HOOK),  # #3814
    # #4483: one row for the whole fleet. A person's ending snoozes the same
    # set of agents; an agent that was not in it going stale files again.
    Kind("fleet_base_image_stale", "base-image-stale-fleet-", _N, CLEARS_HOOK,
         escalates=_a_new_agent_failed),
    Kind("circuit_dormant", "cb-dormant-", _N, CLEARS_HOOK),
    # trinity-enterprise#1176: one row naming every agent whose Claude Code is
    # not applying the managed hooks; a newly named agent breaks a snooze.
    Kind("managed_hooks_skipped", "managed-hooks-skipped-", _N, CLEARS_HOOK,
         escalates=_a_new_agent_failed),
    # -- every other in-repo platform emitter -----------------------------
    Kind("skills_reconcile_refused", "skills-reconcile-", _N, CLEARS_HOOK,
         escalates=_orphans_at_least_doubled),
    Kind("skills_fleet_reinject", "skills-fleet-reinject-", _D, CLEARS_HOOK,
         escalates=_a_new_agent_failed),
    Kind("sync_failing", "sync-failing-", _N, CLEARS_HOOK, row_type="sync_failing"),
    # #3254: the episode start is a material key, so a person's ending snoozes
    # re-reads of the SAME divergence episode only; a later episode files.
    Kind("sync_diverged", "sync-diverged-", _N, CLEARS_HOOK, row_type="sync_diverged",
         material_keys=("diverged_since",)),
    Kind("git_bloat_size", "git-bloat-", _N, CLEARS_HOOK, row_type="git_bloat"),
    Kind("git_bloat_maintenance", "git-bloat-", _N, CLEARS_HOOK, row_type="git_bloat"),
    # #3254: the episode marker is a material key, so a person's ending snoozes
    # re-reads of the SAME episode only; one after a recovery differs and files.
    Kind("db_backup_failure", "db-backup-", _D, CLEARS_HOOK, material_keys=("last_success_at",)),
    Kind("db_backup_stale", "db-backup-", _D, CLEARS_HOOK, material_keys=("last_success_at",)),
    Kind("log_archive_unwritable", "log-archive-", _D, CLEARS_HOOK,
         material_keys=("last_writable_at",)),
    Kind("retention_refused", "retention-guard-", _D, CLEARS_HOOK, material_keys=("reason", "window_days")),
    Kind("system_seed", "system-seed-", _N, CLEARS_HOOK),
    Kind("git_token_scrub_refused", "ent615-git-token-scrub-", _D, CLEARS_HOOK),
    Kind("git_token_scrub_unreadable", "ent615-git-token-scrub-unreadable-", _D, CLEARS_HOOK),
    # #3254: an episode marker is a material key, so a person's ending snoozes
    # re-reads of the SAME episode only; a new episode differs and files.
    Kind("queue_flood", "queue-flood-", _D, CLEARS_HOOK, budgeted_type="queue_flood",
         material_keys=("episode_started_at",)),
    # #4257: the episode is the admission of the head that started the stall,
    # so a person's ending snoozes re-reads of THAT stall only; a later one
    # after the queue recovered carries a different marker and files.
    Kind("dispatch_queue_stalled", "queue-stall-", _D, CLEARS_HOOK,
         material_keys=("episode_started_at",)),
    # #4281: one row per agent x creator whose enabled schedules run as a shared
    # person. Bounded by the agent's share list (not budgeted: the cap would hide
    # a sixth person). A person's ending is final per cause, because the
    # condition keeps reading true for a schedule the owner decided to accept.
    Kind("schedule_runs_restricted", "schedule-restricted-", _N, CLEARS_HOOK,
         material_keys=("cause",), person_ending_is_final=True),
    Kind("alert_budget", "alert-budget-", _D, CLEARS_HOOK, material_keys=("filled_by",)),
    Kind("skill_not_found", "skill-not-found-", _D, CLEARS_HOOK, budgeted_type="skill_not_found"),
    Kind("effect_unguarded", "effect-unguarded-", _D, CLEARS_LIFETIME_ONLY,
         budgeted_type="effect_unguarded"),
    Kind("validation_failed", "val_", _D, CLEARS_LIFETIME_ONLY),
    # -- a person must act: no lifetime ----------------------------------
    Kind("poison", "poison-", None, CLEARS_PERSON),
    # #1408: a paid turn's settle may or may not have charged the payer. Never
    # retried; one row per agent, which a person reconciles in Nevermined.
    Kind("settle_unknown", "settle-unknown-", None, CLEARS_PERSON,
         material_keys=("execution_id",)),
    Kind("portal_inbox_collision", "portal-inbox-collision-", None, CLEARS_PERSON,
         material_keys=("claimants_digest",), person_ending_is_final=True),
    Kind("gitignore_untracked", "gitignore-untracked-", None, CLEARS_PERSON,
         budgeted_type="gitignore_untracked", material_keys=("push_id",)),
    Kind("workspace_problem_report", "workspace-problem-", None, CLEARS_PERSON,
         budgeted_type="workspace_problem_report"),
    # abilityai/trinity-enterprise#1624: one row per agent that kept
    # `visitor_shell` on through the change of its default, filed once at boot
    # from the migration's record. A person's ending is final.
    Kind("visitor_shell_default_changed", "visitor-shell-default-", None, CLEARS_PERSON,
         person_ending_is_final=True),
)

KINDS: Dict[str, Kind] = {k.name: k for k in _BUILTIN_KINDS}


def register(kind: Kind) -> None:
    """Register a kind defined outside this module (the enterprise emitters).

    A duplicate name is refused: two emitters silently sharing a kind would
    share subjects, and one's clear would end the other's alert.

    The prefix must be platform-reserved (trinity-enterprise#1111, T4). `Kind`
    has always DOCUMENTED that requirement and never checked it, so a kind
    registered from outside this repo could mint rows under a prefix an agent
    is free to author — and then the agent can pre-create the id of the alert
    about itself and swallow it through ON CONFLICT DO NOTHING (#1632, #2744).
    An external emitter reserves its prefix with
    `operator_queue_service.reserve_id_prefix` first. Imported inside the
    function: this module is a stdlib-only leaf that `operator_queue_service`
    itself imports, and a module-level import would close that ring.
    """
    if kind.name in KINDS:
        raise ValueError(f"platform alert kind {kind.name!r} is already registered")
    from services import operator_queue_service as _oq

    if not kind.prefix.startswith(_oq.reserved_id_prefixes()):
        raise ValueError(
            f"platform alert kind {kind.name!r}: prefix {kind.prefix!r} is not "
            f"platform-reserved — call operator_queue_service.reserve_id_prefix"
            f"({kind.prefix!r}) first, or an agent can author (and so suppress) "
            f"its own alert's id")
    KINDS[kind.name] = kind


def _kind(name: str) -> Kind:
    try:
        return KINDS[name]
    except KeyError:
        raise KeyError(f"unregistered platform alert kind {name!r}") from None


def lifetime_for(kind_name: str) -> Optional[timedelta]:
    """The kind's lifetime, measured from its last reading; None = never expires."""
    lifetime = _kind(kind_name).lifetime
    if lifetime is None:
        return None
    if lifetime == LIFETIME_NET:
        return timedelta(days=NET_LIFETIME_DAYS)
    return timedelta(days=default_lifetime_days())


# ---------------------------------------------------------------------------
# Key belt / subject
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _belt_key(key: Any) -> str:
    if isinstance(key, bool) or not isinstance(key, (str, int)):
        raise ValueError(f"platform alert key must be a string, got {type(key).__name__}")
    text = str(key).strip()
    if not text:
        raise ValueError("platform alert key is empty")
    if _KEY_RE.match(text):
        return text
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def subject_for(kind_name: str, key: Any) -> Optional[str]:
    """``"<kind>:<key>"`` with the key belted: id-shaped and ≤128 chars stays,
    anything else becomes ``sha256(key)[:16]``. An event kind has no subject
    (None); a condition kind without a usable key raises ValueError."""
    kind = _kind(kind_name)
    if kind.event:
        return None
    return f"{kind.name}:{_belt_key(key)}"


# ---------------------------------------------------------------------------
# Legacy subject derivation (the upgrade sweep's one source of id parsing)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LegacyMatch:
    """A pre-#3246 row read back: its kind, and its subject when the id (+ one
    named context key) identifies the condition. ``subject is None`` means
    "this kind, but the row does not say which condition" — never guessed."""

    kind: str
    subject: Optional[str]


_TS = r"\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?"
_DAY = r"\d{4}-\d{2}-\d{2}"


def _rx(pattern: str) -> Callable[[str], Optional[str]]:
    compiled = re.compile(pattern)

    def parse(rest: str, _ctx: Mapping) -> Optional[str]:
        m = compiled.fullmatch(rest)
        return m.group(1) if m else None

    return parse


def _ctx_str(ctx: Mapping, name: str) -> Optional[str]:
    value = ctx.get(name)
    return value if isinstance(value, str) and value.strip() else None


def _headroom(rest: str, _ctx: Mapping) -> Optional[str]:
    # sub-headroom-{safe_sid}-{episode}-{tier} | sub-headroom-fleet-{episode};
    # episode is a day or `unknown-<day>`. Non-greedy sid so `unknown-` is
    # read as the episode, not swallowed into a sid.
    m = re.fullmatch(rf"(.+?)-(?:unknown-)?{_DAY}-(?:warn|crit)", rest)
    if m:
        return m.group(1)
    if re.fullmatch(rf"fleet-(?:unknown-)?{_DAY}", rest):
        return "fleet"
    return None


def _legacy_adoption(rest: str, ctx: Mapping) -> Optional[str]:
    # Steady state carries sha256(raw url)[:12]; the failure branch is
    # timestamped and carries only the SCRUBBED url in context. For a URL with
    # no embedded credentials the two hashes agree; for one with credentials
    # the failure rows land on a second subject — two survivors, never a wrong
    # merge.
    m = re.fullmatch(r"refused-([0-9a-f]{12})", rest)
    if m:
        return m.group(1)
    url = _ctx_str(ctx, "url")
    if url and re.fullmatch(_TS, rest):
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:12]
    return None


def _effect_unguarded(_rest: str, ctx: Mapping) -> Optional[str]:
    effect, reason = _ctx_str(ctx, "effect_type"), _ctx_str(ctx, "reason")
    return f"{effect}:{reason}" if effect and reason else None


def _alert_budget(rest: str, ctx: Mapping) -> Optional[str]:
    return _ctx_str(ctx, "alert_type") or _rx(r".+-([a-z0-9_]+)-b\d+")(rest, ctx)


def _context_key(name: str) -> Callable[[str, Mapping], Optional[str]]:
    return lambda _rest, ctx: _ctx_str(ctx, name)


def _constant(value: str) -> Callable[[str, Mapping], Optional[str]]:
    return lambda _rest, _ctx: value


def _whole(rest: str, _ctx: Mapping) -> Optional[str]:
    return rest or None


def _no_subject(_rest: str, _ctx: Mapping) -> Optional[str]:
    return None


def _db_backup(rest: str, ctx: Mapping) -> Tuple[str, Optional[str]]:
    alert_type = ctx.get("alert_type")
    if alert_type in ("db_backup_failure", "db_backup_stale"):
        return alert_type, _ctx_str(ctx, "backup_dir")
    return "db_backup_failure", None


_scrub_day_key = _rx(rf"(.+)-{_DAY}")


def _token_scrub_unreadable(rest: str, ctx: Mapping) -> Tuple[str, Optional[str]]:
    # The refusal prefix is a prefix of this one, so a refusal row of an agent
    # named `unreadable…` lands here too. Its context is the sweep's counts
    # report (`refused`); this kind's is `{"reason": "root_readable=0"}`.
    if "refused" in ctx:
        return "git_token_scrub_refused", _scrub_day_key("unreadable-" + rest, ctx)
    return "git_token_scrub_unreadable", _scrub_day_key(rest, ctx)


# (id prefix, kind, key parser) — matched longest prefix first. A parser
# returns the natural key or None. `db-backup-` picks its kind from context.
_LEGACY_PARSERS: Tuple[Tuple[str, str, Callable], ...] = (
    ("sub-headroom-", "subscription_headroom", _headroom),
    ("skills-legacy-adoption-", "skills_legacy_adoption", _legacy_adoption),
    ("base-image-stale-start-", "system_agent_start_failed", _rx(r"(.+)-\d+")),
    ("base-image-stale-pull-", "system_agent_pull_drift", _rx(rf"(.+)-{_TS}")),
    ("base-image-stale-fleet-", "fleet_base_image_stale", _constant("fleet")),
    ("base-image-stale-", "base_image_stale", _rx(rf"(.+)-{_TS}")),
    ("cb-dormant-", "circuit_dormant", _rx(rf"(.+)-{_TS}")),
    ("skills-reconcile-", "skills_reconcile_refused", _rx(r"(.+)-\d+")),
    ("skills-fleet-reinject-", "skills_fleet_reinject", _constant("fleet")),
    ("sync-failing-", "sync_failing", _rx(rf"(.+)-{_TS}")),
    ("sync-diverged-", "sync_diverged", _rx(rf"(.+)-{_TS}")),
    # Two conditions (size, maintenance) share this prefix and are told apart
    # only in prose: kind known for the lifetime, subject never guessed.
    ("git-bloat-", "git_bloat_size", _no_subject),
    ("db-backup-", "db_backup_failure", _db_backup),
    ("log-archive-", "log_archive_unwritable", _context_key("path")),
    ("retention-guard-", "retention_refused", _rx(r"(.+)-\d+")),
    ("system-seed-", "system_seed", _whole),
    ("ent615-git-token-scrub-unreadable-", "git_token_scrub_unreadable", _token_scrub_unreadable),
    ("ent615-git-token-scrub-", "git_token_scrub_refused", _rx(rf"(.+)-{_DAY}")),
    ("queue-flood-", "queue_flood", _context_key("reason")),
    ("alert-budget-", "alert_budget", _alert_budget),
    ("skill-not-found-", "skill_not_found", _context_key("command")),
    ("effect-unguarded-", "effect_unguarded", _effect_unguarded),
    ("val_", "validation_failed", _rx(r"(.+)_\d{14}")),
    ("poison-", "poison", _whole),
    ("portal-inbox-collision-", "portal_inbox_collision", _whole),
    ("gitignore-untracked-", "gitignore_untracked", _no_subject),
    ("workspace-problem-", "workspace_problem_report", _no_subject),
)
_LEGACY_PARSERS = tuple(sorted(_LEGACY_PARSERS, key=lambda p: -len(p[0])))


def _as_context(context: Any) -> Dict:
    if isinstance(context, dict):
        return context
    if isinstance(context, (str, bytes)) and context:
        try:
            parsed = json.loads(context)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def derive_legacy_subject(request_id: Any, context: Any) -> Optional[LegacyMatch]:
    """Read a pre-#3246 platform row back into (kind, subject).

    None when the prefix is not an in-repo platform kind (an agent's own ask,
    a gate row, an enterprise prefix) — the sweep must leave those alone.
    """
    if not isinstance(request_id, str) or not request_id:
        return None
    ctx = _as_context(context)
    for prefix, kind_name, parse in _LEGACY_PARSERS:
        if not request_id.startswith(prefix) or kind_name not in KINDS:
            continue
        rest = request_id[len(prefix):]
        result = parse(rest, ctx)
        if isinstance(result, tuple):
            kind_name, key = result
        else:
            key = result
        subject = None
        if key is not None:
            try:
                subject = subject_for(kind_name, key)
            except ValueError:
                subject = None
        return LegacyMatch(kind_name, subject)
    return None


# ---------------------------------------------------------------------------
# Upgrade sweep planner (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Stamp:
    """One row write the sweep plans. A field left None is not written."""

    id: Any
    subject: Optional[str] = None
    last_seen_at: Optional[str] = None
    expires_at: Optional[str] = None
    context: Optional[Dict] = None


@dataclass(frozen=True)
class SweepPlan:
    # survivors: subject + last_seen_at + context.seen_count, expires_at when it was NULL
    survivor_stamps: Tuple[Stamp, ...] = ()
    # pending duplicates to end as one batch: cancelled / platform / superseded
    ended_ids: Tuple[Any, ...] = ()
    # known kind, no derivable subject: expires_at only (so it leaves on its own)
    lifetime_stamps: Tuple[Stamp, ...] = ()
    # person-ended rows inside the snooze window: subject only (read by the seam)
    snooze_stamps: Tuple[Stamp, ...] = field(default=())

    def is_empty(self) -> bool:
        return not (self.survivor_stamps or self.ended_ids
                    or self.lifetime_stamps or self.snooze_stamps)


def _iso_z(dt: datetime) -> str:
    # Same shape as utils.helpers.utc_now_iso (Invariant #16).
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _age_key(row: Mapping) -> Tuple:
    # Newest wins: created_at, then id (the #3130 rule); NULL created_at is oldest.
    created = row.get("created_at")
    return (created is not None, created or "", str(row.get("id")))


def plan_sweep(rows: Iterable[Mapping], *, now: datetime) -> SweepPlan:
    """Plan the one-shot upgrade sweep over fetched queue rows.

    ``rows``: mappings with ``id, agent_name, request_id, status, created_at,
    expires_at, context, subject, disposed_by, disposed_at, raised_by``. Rules:

    * Only platform-raised rows (``raised_by`` NULL) whose request id derives
      to an in-repo kind are considered; agent-raised and gate rows, unknown
      and external prefixes are never touched.
    * Pending rows are grouped by ``(agent_name, subject)``. A row that already
      carries a subject holds the slot (it is the seam's live row); otherwise
      the newest by ``created_at`` then ``id`` survives. Every other pending
      row of the group is ended.
    * Survivors are stamped with ``subject``, ``last_seen_at = created_at``
      (``now`` when NULL), ``context.seen_count = 1`` and — only when
      ``expires_at`` is NULL and the kind has a lifetime — ``now + lifetime``.
    * Pending rows of a known kind with no derivable subject get the lifetime
      stamp only.
    * Person-ended rows whose ending falls inside the snooze window get
      ``subject`` only, so the seam's snooze can see them.
    * Planning over the plan's own result yields an empty plan.
    """
    if now.tzinfo is None:
        raise ValueError("plan_sweep needs an aware `now`")
    snooze_since = now - snooze_window()

    groups: Dict[Tuple[Any, str], list] = {}
    lifetime_stamps, snooze_stamps = [], []
    for row in rows:
        if row.get("raised_by") is not None:
            # An agent's own ask or a gate row: never the platform's, whatever
            # its id looks like (the prefix was unreserved when it was minted).
            continue
        match = derive_legacy_subject(row.get("request_id"), row.get("context"))
        if match is None:
            continue
        stored_subject = row.get("subject")
        status = row.get("status")
        if status == "pending":
            subject = stored_subject or match.subject
            if subject is not None:
                groups.setdefault((row.get("agent_name"), subject), []).append(row)
                continue
            lifetime = lifetime_for(match.kind)
            if lifetime is not None and row.get("expires_at") is None:
                lifetime_stamps.append(Stamp(id=row.get("id"), expires_at=_iso_z(now + lifetime)))
            continue
        if (stored_subject is None and match.subject is not None
                and row.get("disposed_by") == "person"):
            disposed = _parse_iso(row.get("disposed_at"))
            if disposed is not None and disposed >= snooze_since:
                snooze_stamps.append(Stamp(id=row.get("id"), subject=match.subject))

    survivor_stamps, ended_ids = [], []
    for (_agent, subject), members in groups.items():
        holders = [r for r in members if r.get("subject")]
        survivor = max(holders or members, key=_age_key)
        ended_ids.extend(r.get("id") for r in members if r is not survivor)
        if survivor.get("subject"):
            continue
        match = derive_legacy_subject(survivor.get("request_id"), survivor.get("context"))
        lifetime = lifetime_for(match.kind)
        expires_at = None
        if lifetime is not None and survivor.get("expires_at") is None:
            expires_at = _iso_z(now + lifetime)
        context = dict(_as_context(survivor.get("context")))
        context["seen_count"] = 1
        survivor_stamps.append(Stamp(
            id=survivor.get("id"),
            subject=subject,
            last_seen_at=survivor.get("created_at") or _iso_z(now),
            expires_at=expires_at,
            context=context,
        ))

    return SweepPlan(
        survivor_stamps=tuple(survivor_stamps),
        ended_ids=tuple(ended_ids),
        lifetime_stamps=tuple(lifetime_stamps),
        snooze_stamps=tuple(snooze_stamps),
    )


# ---------------------------------------------------------------------------
# The seam: observe / clear / reconcile (#3246 C4)
#
# Every import below is function-local: this module stays a stdlib-only leaf
# at import time (the migration tracks import `plan_sweep` from it, and
# `operator_queue_service` calls back into it — a module-level import of the
# service graph would close the cycle E1 names).
# ---------------------------------------------------------------------------

OBSERVED_CREATED = "created"
OBSERVED_UPDATED = "updated"
OBSERVED_SNOOZED = "snoozed"
OBSERVED_REFUSED_UNREGISTERED = "refused_unregistered"
OBSERVED_REFUSED_AT_BUDGET = "refused_at_budget"
OBSERVED_FAILED = "failed"

_PRIORITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def priority_rank(priority: Optional[str]) -> int:
    """Where a priority sits on the alert ladder: low 0 < medium 1 < high 2 <
    critical 3; anything else reads as low (#4636 — an emitter deciding
    whether a reading outranks its pending row)."""
    return _PRIORITY_RANK.get(priority, 0)


def _snoozed_by(kind: Kind, ended: Optional[Mapping], priority: str, context: Mapping) -> bool:
    """A person ended this subject's row inside the snooze window (at any time,
    for a kind whose `person_ending_is_final`), and the new reading is neither
    a priority increase, a material change, nor worse by the kind's
    ``escalates`` rule."""
    if not ended:
        return False
    if _PRIORITY_RANK.get(priority, 0) > _PRIORITY_RANK.get(ended.get("priority"), 0):
        return False
    old = _as_context(ended.get("context"))
    if kind.escalates is not None and kind.escalates(context, old):
        return False
    # #3254 (D11): a material key the ended row does not carry is not a change.
    # An unknown old value shows nothing moved, and rows filed before the key
    # existed (pre-seam legacy rows) carry none. Not for a kind whose ending is
    # final: there it would silence every later value for good, so a keyless
    # ending re-alerts once and the new row carries the key.
    lenient = not kind.person_ending_is_final
    return all((lenient and k not in old) or context.get(k) == old.get(k)
               for k in kind.material_keys)


def _spawn(factory: Callable[[], Any], *, agent_name: str, kind: str) -> None:
    # #4055: `spawn_on_loop`'s done-callback only drops the task from its
    # in-flight set, so a follow-up that raised (an alert-budget episode that
    # failed to write, a broadcast) left no trace. Log it here, once.
    async def _logged():
        try:
            await factory()
        except Exception:  # noqa: BLE001 — the row is committed; report, never propagate
            logger.error("[platform-alerts] a follow-up for %s/%s raised", agent_name, kind,
                         exc_info=True)

    try:
        from services import operator_resume_service
        operator_resume_service.spawn_on_loop(_logged)
    except Exception:  # noqa: BLE001 — the row is committed; a lost trigger is not fatal
        logger.warning("[platform-alerts] could not schedule a follow-up", exc_info=True)


def _emit_alert_raised(agent_name: str, kind: str, priority: str, row: Mapping) -> None:
    """#4962: a NEW alert row wakes whoever watches this agent. Never raises.

    Only a created row (an update in place or a snooze is not news), never a row
    about a person (the queue's machine reads never return one either), and
    identifiers only: the subscriber reads the row through the queue read.
    Not agent-originated: the platform filed it about the agent.
    """
    try:
        from services import event_dispatch_service
        from services.operator_queue_service import rows as oq_rows

        request_id = row.get("request_id") or row.get("id")
        if not request_id or oq_rows.is_about_a_person({"request_id": request_id}):
            return
        event_dispatch_service.spawn_attention_event(
            agent_name, event_dispatch_service.ALERT_RAISED_EVENT,
            {"request_id": request_id, "kind": kind, "priority": priority},
            agent_originated=False)
    except Exception:  # noqa: BLE001 — an alert must never break its emitter
        logger.warning("[platform-alerts] attention event for %s/%s not spawned", agent_name, kind,
                       exc_info=True)


def renotify_after() -> Optional[timedelta]:
    """#4962: the re-notify window, or None when the admin turned it off (`0`).

    An unreadable setting falls back to the default rather than to off: a
    typo must not silence every subscriber.
    """
    try:
        from services.settings_service import settings_service
        hours = int(settings_service.get_ops_setting(RENOTIFY_SETTING, int))
    except Exception:  # noqa: BLE001 — a setting read must never break an alert
        hours = DEFAULT_RENOTIFY_HOURS
    return timedelta(hours=hours) if hours > 0 else None


def persisting_due(first_seen_at: Any, previous_seen_at: Any, seen_at: Any,
                   window: Optional[timedelta]) -> bool:
    """#4962: did the reading at `seen_at` cross a re-notify boundary?

    Boundaries sit at every whole multiple of `window` after the row's first
    reading. A reading is due when it lands in a later window than the reading
    before it, so an open alert is announced again at most once per window,
    and only while it is still being read. A pure function of timestamps the
    locked touch already holds (`db.create_platform_operator_queue_item`), so
    two workers' readings, serialized by that lock, can never both cross the
    same boundary. Off (`window` None or not positive) or any unreadable
    timestamp: never due. A row with no previous reading counts from its first.
    """
    if window is None or window <= timedelta(0):
        return False
    first = _parse_iso(first_seen_at)
    now = _parse_iso(seen_at)
    if first is None or now is None:
        return False
    prev = _parse_iso(previous_seen_at) or first
    current_window = (now - first) // window
    return current_window >= 1 and current_window > (prev - first) // window


def _emit_alert_persisting(agent_name: str, kind: str, out: Mapping) -> None:
    """#4962: an OPEN alert that kept recurring past the re-notify window is
    announced again as `agent.alert.persisting`. Never raises.

    Only an in-place update of a pending row reaches here (a row a person or
    the platform ended is never touched again, so the re-announce stops when
    the alert is acknowledged or cleared), never a row about a person, and
    identifiers, enums, counts and timestamps only.
    """
    try:
        row = out.get("row") or {}
        if row.get("status", "pending") != "pending":
            return
        if not persisting_due(row.get("created_at"), out.get("previous_last_seen_at"),
                              row.get("last_seen_at"), renotify_after()):
            return
        from services import event_dispatch_service
        from services.operator_queue_service import rows as oq_rows

        request_id = row.get("request_id") or row.get("id")
        if not request_id or oq_rows.is_about_a_person({"request_id": request_id}):
            return
        context = row.get("context") if isinstance(row.get("context"), Mapping) else {}
        seen = context.get("seen_count")
        event_dispatch_service.spawn_attention_event(
            agent_name, event_dispatch_service.ALERT_PERSISTING_EVENT,
            {"request_id": request_id, "kind": kind, "priority": row.get("priority"),
             "seen_count": seen if isinstance(seen, int) else None,
             "first_seen_at": row.get("created_at"), "last_seen_at": row.get("last_seen_at")},
            agent_originated=False)
    except Exception:  # noqa: BLE001 — an alert must never break its emitter
        logger.warning("[platform-alerts] persisting event for %s/%s not spawned", agent_name, kind,
                       exc_info=True)


async def _broadcast_sync(agent_name: str) -> None:
    """Thin trigger (#918: identifiers only); listeners refetch the access-controlled list.

    Keyed by the row's host agent, like the create path's `operator_queue_new`,
    so the scope filter delivers it only to clients who may see that agent's
    queue (ent#467). The poller's fleet-level `operator_queue_sync` is one
    trigger per cycle spanning agents; this one is always about one row.
    """
    from services import operator_queue_service as oqs
    manager = oqs._websocket_manager
    if manager:
        await manager.broadcast(json.dumps({
            "type": "operator_queue_sync",
            "data": {"agent_name": agent_name},
        }))


def observe(
    agent_name: str,
    kind: str,
    key: Any = None,
    *,
    title: str,
    question: str,
    priority: str = "high",
    context: Optional[Mapping] = None,
    keep_text: bool = False,  # #3254: a pending row keeps its text; the reading only counts
    to_email: Optional[str] = None,
) -> str:
    """Report a new reading of a platform condition (#3246). Never raises.

    The subject's pending row is updated in place (one row per subject, the
    latest reading); with no pending row, a reading a person ended inside the
    snooze window (`OPERATOR_PLATFORM_ALERT_SNOOZE_DAYS`, default 7; at any
    time, for a kind whose `person_ending_is_final`) files nothing unless its
    priority rose, a `material_keys` value changed or the kind's `escalates`
    rule calls it worse; else
    a fresh row is filed with the kind's lifetime as `expires_at`, measured
    from this reading. Returns one of the ``OBSERVED_*`` outcomes.

    ``to_email`` addresses a fresh row to one person, so it reaches their
    Workspace Inbox as well as the Operating Room. The caller passes a
    platform-derived address (the agent's owner), never agent-authored text.
    """
    try:
        k = KINDS.get(kind)
        if k is None:
            logger.error("[platform-alerts] refusing an alert of unregistered kind %r for %s",
                         kind, agent_name)
            return OBSERVED_REFUSED_UNREGISTERED
        from database import db
        from utils.helpers import utc_now_iso

        subject = subject_for(kind, key)
        ctx = dict(context) if isinstance(context, Mapping) else {}
        now = datetime.now(timezone.utc)
        if subject is not None and db.find_pending_operator_queue_by_subject(agent_name, subject) is None:
            # #3254 (D11): a final person ending is read whenever it happened.
            since = (_iso_z(datetime(1970, 1, 1, tzinfo=timezone.utc)) if k.person_ending_is_final
                     else _iso_z(now - snooze_window()))
            ended = db.find_person_ended_operator_queue_by_subject(agent_name, subject, since)
            if _snoozed_by(k, ended, priority, ctx):
                return OBSERVED_SNOOZED
        lifetime = lifetime_for(kind)
        stem = _belt_key(key) + "-" if subject is not None else ""
        item = {
            "id": f"{k.prefix}{stem}{utc_now_iso()}",
            "type": k.row_type or k.budgeted_type or "alert",
            "status": "pending",
            "priority": priority,
            "title": title,
            "question": question,
            "context": ctx,
            "created_at": utc_now_iso(),
            "expires_at": _iso_z(now + lifetime) if lifetime is not None else None,
        }
        if to_email:
            item["addressed_to_email"] = to_email
        cap = None
        if k.budgeted_type:
            from services import operator_queue_service as oqs
            cap = oqs.OPERATOR_ALERT_MAX_PENDING_PER_TYPE
        out = db.create_platform_operator_queue_item(
            agent_name, item, subject=subject, max_pending_for_type=cap,
            keep_text=keep_text,
            # #3254: the snooze decided again under the create's lock, on its own cutoff
            snooze_since=_iso_z(now - snooze_window()),
            snoozed=lambda ended: _snoozed_by(k, ended, priority, ctx))
        if out["outcome"] == OBSERVED_REFUSED_AT_BUDGET:
            from services import operator_queue_service as oqs
            _spawn(lambda: oqs._maybe_emit_alert_budget_episode(
                agent_name, k.budgeted_type, ctx.get("triggered_by")),
                agent_name=agent_name, kind=kind)
            return OBSERVED_REFUSED_AT_BUDGET
        if out.get("changed"):
            _spawn(lambda: _broadcast_sync(agent_name), agent_name=agent_name, kind=kind)
        if out["outcome"] == OBSERVED_CREATED:
            _emit_alert_raised(agent_name, kind, priority, out.get("row") or item)
        elif out["outcome"] == OBSERVED_UPDATED:
            _emit_alert_persisting(agent_name, kind, out)
        return out["outcome"]
    except Exception:  # noqa: BLE001 — an alert must never break its emitter
        logger.error("[platform-alerts] observe failed for %s/%s", agent_name, kind, exc_info=True)
        return OBSERVED_FAILED


def _end(rows: Iterable[Mapping], reason: Optional[str]) -> int:
    ids = [r["id"] for r in rows if r]
    if not ids:
        return 0
    from services import ask_service
    return len(ask_service.clear_platform(ids, reason=reason or ask_service.CONDITION_CLEARED).rows)


def _refuses_person_kind(agent_name: str, kind: str, verb: str) -> bool:
    """#4053: a must-act kind (`clears="person"`) is ended by a person only.
    Refused here, at runtime, whatever the call site looks like: the AST scan
    in `test_no_clear_site_names_a_person_kind` sees only a literal kind."""
    k = KINDS.get(kind)
    if k is None or k.clears != CLEARS_PERSON:
        return False
    logger.error("[platform-alerts] refusing to %s %s/%s: a person must act on this kind",
                 verb, agent_name, kind)
    return True


def clear(agent_name: str, kind: str, key: Any = None, *, reason: Optional[str] = None) -> int:
    """The condition behind `(agent, kind, key)` cleared: the platform ends its
    pending row (ent#611 ledger, `disposed_by = 'platform'`). A row a person
    ended first is untouched. A `clears="person"` kind is never ended (#4053).
    Returns the number ended; never raises."""
    try:
        if _refuses_person_kind(agent_name, kind, "clear"):
            return 0
        subject = subject_for(kind, key)
        if subject is None:
            return 0
        from database import db
        return _end([db.find_pending_operator_queue_by_subject(agent_name, subject)], reason)
    except Exception:  # noqa: BLE001
        logger.error("[platform-alerts] clear failed for %s/%s", agent_name, kind, exc_info=True)
        return 0


def reconcile(agent_name: str, kind: str, live_keys: Iterable[Any]) -> int:
    """End every pending row of `kind` for `agent_name` whose key is not in
    `live_keys` — for an emitter that knows the full current set rather than
    each clear. A `clears="person"` kind is never ended (#4053). Returns the
    number ended; never raises."""
    try:
        _kind(kind)
        if _refuses_person_kind(agent_name, kind, "reconcile"):
            return 0
        live = {subject_for(kind, key) for key in live_keys}
        from database import db
        rows = db.list_operator_queue_items(agent_name=agent_name, status="pending", limit=1000)
        stale = [r for r in rows
                 if (r.get("subject") or "").startswith(f"{kind}:") and r["subject"] not in live]
        return _end(stale, None)
    except Exception:  # noqa: BLE001
        logger.error("[platform-alerts] reconcile failed for %s/%s", agent_name, kind, exc_info=True)
        return 0
