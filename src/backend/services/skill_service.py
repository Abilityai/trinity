"""
Skills Service - Git sync and skill management.

Manages the skills library:
- Sync from GitHub repository
- List available skills (with the frontmatter contract, ent#183)
- Get skill content
- Inject skills into running agents as FULL directory packages

Skills are stored in a GitHub repository as `<root>/<name>/SKILL.md`
(+ scripts/, templates, resources), where each source's root resolves per
ent#332 — catalog.yaml `skills_root:` → `skills/` probe → `.claude/skills/`
fallback. Agent-side, packages ALWAYS land at `~/.claude/skills/<name>/`
(arcnames are rewritten at packaging).

The local clones are stored under /data/skills-library/

Injection (ent#183) ships the whole skill directory: a vetted tar built from
`git archive` is POSTed to the EXISTING agent-server restore primitive
(`POST /api/agent-server/restore`, #384/#1169 — allowlist + traversal-guarded),
followed by manifest-based pruning of files a previous injection wrote that the
new package no longer carries. Pure packaging primitives live in
`services/skill_packaging.py`; this module owns orchestration only.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from database import db
from services.settings_service import (
    get_skills_library_url,
    get_skills_library_branch,
    get_github_pat,
    get_gitlab_pat,
)
from services.agent_client import get_agent_client, AgentClientError
from services import skill_packaging as pkg
from services.skill_source_clone import (
    QUARANTINE_SUFFIX,
    SOURCE_ID_RE,
    SkillSourceClone,
    redact,
)
from urllib.parse import urlparse

from utils.url_validation import (
    ALLOWED_SKILLS_LIBRARY_HOSTS,
    GITLAB_SKILLS_LIBRARY_HOST,
    skills_library_credential_host,
    skills_library_host_kind,
    reject_embedded_credentials,
    strip_url_credentials,
    validate_skills_library_url,
)

try:  # Redis is optional here: the injection lock fails open without it.
    import redis as _redis_lib
except Exception:  # noqa: BLE001 — import guard
    _redis_lib = None

# The shared ownership-checked single-flight lock (#1920). Leaf module (stdlib +
# redis), so importing it here adds no heavy dependency.
from redis_breaker_util import SingleFlightLock  # noqa: E402

logger = logging.getLogger(__name__)

# #2703 — how long an assign request waits for delivery before answering
# `in_progress` and letting the injection finish in the background. The
# axios default is 30 s (`api.js`) and a single skill restore is bounded only
# by `_RESTORE_TIMEOUT`, so an unbounded await turns a committed row into a
# client-side "save failed". A CONSTANT, not a knob — and literally so (the
# #1644 rule): neither compose forwards an env var for it, and an unforwarded
# `os.environ.get` would be inert while still reading as configurable. The
# frontend's request timeout (45 s) is sized against this value.
SKILL_DELIVERY_BUDGET_SECONDS = 20.0
# One retry on `SkillInjectionBusy` before reporting it: an assign that lands
# while the START path holds the lock would otherwise never be delivered — the
# start read its name list before the row existed, and "applies on next start"
# would be a lie about a start that just happened.
_DELIVERY_BUSY_RETRY_SECONDS = 2.0

# ---- agent_skills_changed thin trigger (#2703) --------------------------------
#
# Every writer of an agent's `~/.claude/skills/` listing tells open surfaces to
# refetch: assign / unassign / bulk replace / manual Sync (the router paths), a
# budget-exceeded delivery finishing in the background, and the fleet re-inject
# sweep. It lives HERE and not in the router because two of those writers are
# services (Invariant #1). IDENTIFIERS ONLY — `/ws` is SCOPE_ALL and unfiltered
# (the #918 / ent#305 rule), so a payload carrying skill names would hand every
# authenticated `/ws` client which library skills every tenant's agents run.
# Listeners refetch through the access-controlled routes.
_ws_manager = None


def set_websocket_manager(ws_manager) -> None:
    """Set the WebSocket manager for the `agent_skills_changed` trigger."""
    global _ws_manager
    _ws_manager = ws_manager


def _via_sets_or_empty(agent_name: str) -> Dict[str, List[str]]:
    """``skill → [assigned sets naming it]`` (ent#530); ``{}`` on any failure."""
    try:
        from services.skill_set_service import via_sets_map
        return via_sets_map(agent_name)
    except Exception as e:  # noqa: BLE001 — annotation only
        logger.debug("[ent#530] via_sets unavailable for %s: %s", agent_name, e)
        return {}


async def broadcast_skills_changed(agent_name: str) -> None:
    """Fleet-wide `agent_skills_changed` for ONE agent. Best-effort — a delivery
    failure never fails the write that triggered it."""
    if _ws_manager is None:
        return
    try:
        await _ws_manager.broadcast(
            json.dumps({"type": "agent_skills_changed", "agent_name": agent_name})
        )
    except Exception:  # noqa: BLE001
        logger.debug("agent_skills_changed broadcast failed", exc_info=True)


# Strong references to deliveries that outlived their request budget — asyncio
# holds only a weak reference to a bare `create_task` (the #1083 lesson).
_BACKGROUND_DELIVERIES: set = set()

# Local path for skills library clone
SKILLS_LIBRARY_PATH = Path("/data/skills-library")

# Route Redis URL resolution through config (#589/#645): a direct
# os.getenv here would bypass config.py's credential gate. Import-guarded so
# the module still loads in host-side unit tests without backend config.
try:
    from config import REDIS_URL as _REDIS_URL
except Exception:  # noqa: BLE001 — no config → lock fails open (see _acquire_inject_lock)
    _REDIS_URL = ""

# Issue #184 (UnderDefense pentest 3.3.1): override git's default
# User-Agent (`git/<version> (libcurl/...)`) on every HTTP-bearing git
# subcommand so outbound requests don't fingerprint the backend stack.
# The SSRF allowlist (#179) already locks the destination to github.com,
# but defense-in-depth: even if the allowlist is ever loosened, the UA
# stays generic. Constant intentionally has no version suffix to avoid
# yet another version string drifting against VERSION / package.json.
_GIT_HTTP_UA_ARGS = ["-c", "http.useragent=Trinity-Skills-Sync"]

# Restore POSTs carry whole skill packages — the 30s client default is for
# single-file writes; #1169 uses 300s for the same endpoint.
_RESTORE_TIMEOUT = 300.0
_EXEC_TIMEOUT = 30
# Must outlive the worst-case injection (N skills × restore + repair retry +
# prune deletes) — an expiring lock evaporates exactly in the slow case.
_INJECT_LOCK_TTL_SECONDS = 1800

# ent#236 — durable sync status. `_last_sync`/`_last_commit_sha` are per-PROCESS
# fields, and the backend runs `--workers 2`: the worker answering
# GET /skills/library/status is usually not the worker that synced, so the panel
# showed a stale timestamp and could NEVER show a sync error. These rows are the
# cross-worker truth; the in-memory fields stay as a fast path.
SKILLS_LAST_SYNC_KEY = "skills_library_last_sync"
SKILLS_LAST_STATUS_KEY = "skills_library_last_status"
SKILLS_LAST_ERROR_KEY = "skills_library_last_error"
SKILLS_LAST_COMMIT_KEY = "skills_library_last_commit"

# A stored error string is rendered in the admin Settings panel; git stderr is
# already PAT-scrubbed by the callers, but cap it so one pathological failure
# can't push a multi-KiB blob into system_settings.
_SYNC_ERROR_MAX_CHARS = 500

# Cross-worker sync lock (ent#236). Before scheduled sync existed, two
# concurrent `sync_library()` calls needed two admins clicking at the same
# instant; now the leader's timer fires on its own and can land on top of a
# manual click. Both run `git fetch` + `git reset --hard` against the SAME clone
# at `/data/skills-library`, and a reset landing between an injection's
# `git ls-tree` (version) and its `git archive` (content) hands an agent a
# package stamped with the wrong tree SHA.
_SYNC_LOCK_KEY = "skills:library:sync"
_SYNC_LOCK_TTL_SECONDS = 300


def _scrub_pat(text: str) -> str:
    """Replace credentials in the authority of any URL. Never raises.

    Delegates to `skill_source_clone.redact` (ent#347). These were two separate
    hand-written patterns that had drifted apart and were each wrong in a
    different way — the one duplication that matters, since the value it guards
    lands in DURABLE admin-rendered state (`skills_library_last_error`) and in
    an HTTP `detail`. One pattern, one place; that place is now
    `utils.url_validation.scrub_url_credentials_in_text`, which shares an
    authority grammar with the single-URL `strip_url_credentials` (#2052 — the
    same drift one level up: the free-text pattern was anchored on a literal
    `https://`, so the protocol-relative, scheme-less and alternate-scheme URLs
    a stored source row may legitimately carry slipped past it).

    The try/except stays: this wrapper's own contract is "never raises", and it
    is called on a `str(e)` from an arbitrary exception whose `__str__` can
    itself blow up. `redact` is total for `str`/`None`, so this is belt to its
    suspenders rather than a live branch.
    """
    try:
        return redact(text)
    except Exception:  # noqa: BLE001
        return ""


# Host for the reconcile alarm's `agent_name` (the column is NOT NULL, no FK).
# Leading underscore is deliberate: `utils.helpers.sanitize_agent_name` strips
# leading non-alphanumerics, so this name is uncreatable through agent creation
# and can never collide with a real agent — whose owner would otherwise inherit
# the item's ACL and whose 5s queue-sync loop would start writing it into that
# agent's queue file (#1644 precedent).
RECONCILE_ALARM_AGENT_NAME = "_skills-sync"


def skills_alarm_last_read_before(kind: str, key: str, since: str, *,
                                  row_reached: Optional[Callable[[Dict[str, Any]], bool]] = None,
                                  ) -> bool:
    """True when the `_skills-sync` host holds a pending `<kind>:<key>` row
    whose LAST reading is older than `since` (ISO-8601 UTC) — the only kind of
    row a recovery observed from `since` on may end (#3254, R10). With
    `row_reached`, the row must also pass it: the caller's evidence must cover
    what the row reports (the fleet sweep's agents).

    The two skills alarms are raised and cleared by passes that can overlap: a
    reconcile pass on one agent (the start path, a fleet sweep's prune, the
    route), and fleet sweeps (every library sync that moves the commit spawns
    one). An older pass that finishes last must not end a condition a newer
    pass reported after it started. So a caller passes its own start time and
    clears only on True. False when there is no pending row (nothing to end),
    when the row was read at or after `since`, or when anything here cannot be
    read: unknown is never evidence. Never raises.

    Residual: this read and the platform's end are two statements, so a newer
    reading that lands between them is still ended. Closing that needs the
    seam's own end to carry the condition.
    """
    from services import platform_alerts
    from utils.helpers import parse_iso_timestamp

    try:
        subject = platform_alerts.subject_for(kind, key)
        cutoff = parse_iso_timestamp(since)
        # The same indexed one-row lookup `platform_alerts.clear` makes — never
        # a page of the host's queue, which orders by priority before its limit
        # and could leave this row off the page.
        row = db.find_pending_operator_queue_by_subject(RECONCILE_ALARM_AGENT_NAME, subject)
        return (row is not None and parse_iso_timestamp(row["last_seen_at"]) < cutoff
                and (row_reached is None or bool(row_reached(row))))
    except Exception as e:  # noqa: BLE001 — unreadable: leave the alarm standing
        logger.warning(f"could not read the {kind} alarm; leaving it standing: {e}")
        return False


def _read_last_fleet_reinject() -> Optional[Dict[str, Any]]:
    """The persisted last fleet re-inject report, or None. Never raises.

    Status must never 500 over a malformed blob, and a non-dict value is
    treated as absent rather than passed on for a projection to choke on.
    "Malformed" includes a parseable dict whose fields have the wrong TYPE:
    the open status route projects this through `FleetReinjectSummary` as its
    `response_model`, so a `null`/string count would fail response validation
    and 500 the route every agent's Skills tab reads. The blob is checked
    against that same model here, once, for both consumers.
    """
    try:
        from services.skills_sync_service import FLEET_LAST_RUN_KEY
        from models import FleetReinjectSummary

        raw = db.get_setting_value(FLEET_LAST_RUN_KEY, None)
        report = json.loads(raw) if raw else None
        if not isinstance(report, dict):
            return None
        FleetReinjectSummary.model_validate(report)
    except Exception:  # noqa: BLE001
        return None
    return report


class AmbiguousSkillSource(Exception):
    """More than one source row names this repository (trinity-enterprise#692)."""

    def __init__(self, source_ids: List[str]):
        super().__init__(
            "more than one source is registered for this repository; "
            "update the intended one by id"
        )
        self.source_ids = source_ids


# Fields `apply_skill_source` patches when the caller names them.
_APPLY_FIELDS = ("name", "ref", "ref_type", "priority", "enabled")

# `apply_skill_source(credential=...)` default: "not named", distinct from
# None ("clear it") — the same contract as `update_source`.
_CREDENTIAL_UNSET: Any = object()


def _default_source_name(url: str) -> str:
    """`owner/repo` from a normalized repository URL, for a source created by
    an apply that named none."""
    path = urlparse(url).path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return (path or url)[:100]


def apply_skill_source(
    *,
    url: str,
    fields: Dict[str, Any],
    created_by: Optional[str] = None,
    credential: Any = _CREDENTIAL_UNSET,
) -> Tuple[str, Any]:
    """Register-or-update a source keyed on its repository (trinity-enterprise#692).

    `url` must already be validated and normalized by the caller (the router
    runs the same `reject_embedded_credentials` + `validate_skills_library_url`
    as the create route). `fields` holds only what the caller NAMED.

    `credential` (§21.1.7) follows `update_source`: omitted leaves the
    source's own credential alone, `None` clears it, `(token, username)`
    sets it. Naming one always counts as a change (`updated`): the stored
    value is write-only, so "same as before" cannot be decided, and a re-apply
    that rotates a token must land.

    Returns `(action, source)` with action `created` | `updated` | `unchanged`.
    Raises `AmbiguousSkillSource` when two or more rows name the repository
    (same url, different refs) — picking one would be a guess.

    Matching uses `_same_skills_repo`, so the scheme-less spelling the bundled
    default is seeded with matches its normalized form (#2763). A concurrent
    apply that inserts the same (url, ref) first makes our insert lose at the
    DB constraint; that is folded into an update of the row it created. A
    concurrent DELETE of the matched row between our read and our update makes
    the update answer None; that re-resolves (and so re-creates the declared
    source) rather than reporting `updated` over a row that no longer exists.
    """
    from db.skill_sources import DuplicateSkillSource

    named = {k: v for k, v in fields.items() if k in _APPLY_FIELDS and v is not None}

    def _matches():
        return [
            s for s in db.list_skill_sources()
            if _same_skills_repo(strip_url_credentials(s.url or ""), url)
        ]

    def _update(existing) -> Optional[Tuple[str, Any]]:
        changed = {k: v for k, v in named.items() if getattr(existing, k) != v}
        if credential is not _CREDENTIAL_UNSET:
            changed["credential"] = credential
        if not changed:
            return "unchanged", existing
        updated = db.update_skill_source(existing.id, **changed)
        # None: the row was deleted between the match and the update (another
        # admin's DELETE). Reporting `updated` with no row would be a lie the
        # router then 500s on; the caller re-resolves instead.
        return None if updated is None else ("updated", updated)

    def _resolve(matches) -> Optional[Tuple[str, Any]]:
        if len(matches) > 1:
            raise AmbiguousSkillSource(sorted(s.id for s in matches))
        return _update(matches[0])

    # Bounded: each retry needs a concurrent writer to have changed the rows
    # between two of our statements, so a second pass practically always
    # settles; a third failure surfaces as the constraint error it is.
    for _ in range(3):
        matches = _matches()
        if matches:
            outcome = _resolve(matches)
            if outcome is not None:
                return outcome
            continue  # matched row vanished — re-resolve (likely now: create)

        try:
            created = db.create_skill_source(
                name=named.get("name") or _default_source_name(url),
                url=url,
                ref=named.get("ref", "main"),
                ref_type=named.get("ref_type", "branch"),
                enabled=named.get("enabled", True),
                priority=named.get("priority"),
                is_default=False,
                created_by=created_by,
                credential=(
                    credential if credential is not _CREDENTIAL_UNSET else None
                ),
            )
            return "created", created
        except DuplicateSkillSource:
            # A concurrent apply inserted the same (url, ref) first: fold
            # into an update of the row it created.
            matches = _matches()
            if not matches:
                raise
            outcome = _resolve(matches)
            if outcome is not None:
                return outcome
    raise DuplicateSkillSource(
        "the source changed concurrently while it was being applied; retry"
    )


def _synced_target(src) -> Dict[str, Any]:
    """Where a sync went, so its outcome lands only if the row still points
    there (`SkillSourcesOperations.record_sync`, trinity-enterprise#529)."""
    return {"url": src.url, "ref": src.ref, "ref_type": src.ref_type}


# trinity-enterprise#529: the bundled pin and a followed ref are release tags.
# Strict on purpose: `v0.6.0-rc1` is not a release, and `0.6.0` names a
# different tag than `v0.6.0`, so either side failing to match means no move.
_RELEASE_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def _release_version(ref: Optional[str]) -> Optional[Tuple[int, int, int]]:
    match = _RELEASE_TAG.fullmatch((ref or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _follow_bundled_pin_row() -> Optional[Dict[str, str]]:
    """The synchronous half of `follow_bundled_pin`: decide, then move."""
    from config import DEFAULT_SKILL_SOURCE_REF, DEFAULT_SKILL_SOURCE_URL

    url = (DEFAULT_SKILL_SOURCE_URL or "").strip()
    pin = (DEFAULT_SKILL_SOURCE_REF or "").strip()
    src = db.get_default_skill_source()
    if not url or src is None or not src.follows_bundled_pin or not src.enabled:
        return None
    # Exact equality, not `_same_skills_repo`: the seed stored this literal, any
    # admin url edit has already ended following, and the normalizer resolves
    # DNS — at boot, and failing closed on a split-DNS install.
    if src.url != url:
        return None
    current, bundled = _release_version(src.ref), _release_version(pin)
    if current is None or bundled is None or bundled <= current:
        return None
    if db.follow_skill_source_pin(src.id, from_ref=src.ref, to_ref=pin, url=url) is None:
        return None
    return {"source_id": src.id, "from_ref": src.ref, "to_ref": pin}


async def follow_bundled_pin() -> Optional[Dict[str, str]]:
    """Move the untouched seeded default source to a newer bundled pin
    (trinity-enterprise#529). Runs once per backend worker at boot, before the
    skills auto-sync loop starts. Never raises.

    The seed (ent#237) picks the catalog once; the catalog's version stays the
    platform's call for an instance that kept the default. So when
    `DEFAULT_SKILL_SOURCE_REF` is newer than the row's tag and the row still
    points where the seed put it (`follows_bundled_pin`), the ref moves —
    forward only, through the same reset an admin ref edit uses, so the next
    sync fetches the new tag as a moved commit and the ent#236 fleet re-inject
    fires as for any other.

    Returns `{source_id, from_ref, to_ref}` when THIS call moved the row, else
    None. The move is a compare-and-set, so with several workers exactly one
    wins, and only the winner writes the audit row. The audit write is
    best-effort; the row's `followed_from_ref` / `followed_at` are the durable
    record.
    """
    try:
        moved = await asyncio.to_thread(_follow_bundled_pin_row)
    except Exception:  # noqa: BLE001 — boot must not depend on this
        logger.warning("could not follow the bundled skills pin", exc_info=True)
        return None
    if moved is None:
        return None
    logger.info(
        "skills library: default source %s followed the bundled pin %s -> %s",
        moved["source_id"], moved["from_ref"], moved["to_ref"],
    )
    try:
        from services.platform_audit_service import (
            platform_audit_service, AuditEventType,
        )
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action="skill_source_follow_bundled_pin",
            source="system",
            target_type="skill_source",
            target_id=moved["source_id"],
            details={"from_ref": moved["from_ref"], "to_ref": moved["to_ref"]},
        )
    except Exception:  # noqa: BLE001
        pass
    return moved


def _same_skills_repo(stored_url: str, normalized_url: str) -> bool:
    """Do these two strings name the same skills repository? (#2763)

    `normalized_url` has already been through `validate_skills_library_url`;
    `stored_url` comes off a `skill_sources` row and may be in EITHER form —
    the bundled default is seeded from a bare literal (`config.py`'s
    `TRINITY_DEFAULT_SKILL_SOURCE`, no scheme) while a source created through
    `POST /api/skills/sources` is stored normalized. So the stored side is
    normalized here too rather than trusted to already be.

    Fail-safe on an unusable stored value: a row whose url cannot be normalized
    simply does not match, which lands on the refusal branch. That is the
    conservative direction — the alternative is treating an unparseable row as
    equal to the key and silently adopting it.

    Deliberately NOT a general URL-equality helper. It collapses the
    scheme/no-scheme split the platform itself creates, and nothing else:
    `…/repo.git`, a trailing `/` and the bare `owner/repo` shorthand stay
    distinct, and closing that tail is tracked separately. Widening this
    quietly would change which strings count as "already configured", which is
    an ent#346 decision, not a tidy-up.
    """
    if not stored_url or not normalized_url:
        return False
    if stored_url == normalized_url:
        return True
    try:
        return validate_skills_library_url(stored_url) == normalized_url
    except ValueError:
        return False


def _reconcile_max_removals() -> int:
    """Blast-radius cap for start-path reconciliation (ent#236).

    A reconcile proposing more than this many removals for ONE agent refuses
    wholesale. A wiped/reset `agent_skills` table is indistinguishable from a
    legitimate mass-unassign, and keeping files is the fail-safe direction
    (#1638: the destructive default is the one that ships green).
    """
    raw = os.getenv("SKILLS_RECONCILE_MAX_REMOVALS", "")
    try:
        value = int(raw)
        return value if value > 0 else 10
    except (TypeError, ValueError):
        return 10


class SkillInjectionBusy(Exception):
    """Another injection is already running for this agent (Redis lock held)."""


class SkillService:
    """
    Service for managing skills library and skill assignments.

    The skills library is a set of GitHub repositories containing skill
    directory packages under each source's resolved root (ent#332); the
    agent-side install location is always ~/.claude/skills/<name>/.
    """

    def __init__(self):
        # ent#237: the root now HOLDS per-source clones instead of being one.
        # `library_path` is retained as the legacy single-clone location purely
        # so `_adopt_legacy_clone` can recognise and move it.
        self.library_root = SKILLS_LIBRARY_PATH
        self.library_path = SKILLS_LIBRARY_PATH
        self._last_sync: Optional[datetime] = None
        self._last_commit_sha: Optional[str] = None
        # list_skills metadata cache. The key is a fingerprint over EVERY
        # enabled source's commit (not one SHA), so adding, removing, disabling
        # or re-syncing any source invalidates it. A single-SHA key would serve
        # a stale merged list after a second source moved.
        self._list_cache: Tuple[Optional[str], List[Dict[str, Any]]] = (None, [])

    # =========================================================================
    # Sources (ent#237 — multi-source library)
    # =========================================================================

    def _clones(self, enabled_only: bool = True) -> List["SkillSourceClone"]:
        """Build a clone handle per configured source, in RESOLUTION order.

        A source whose stored id/ref is unusable is SKIPPED rather than raised
        on: one malformed row must not blind the whole library. The clone
        constructor is the validator (see skill_source_clone).
        """
        clones: List[SkillSourceClone] = []
        try:
            sources = db.list_skill_sources(enabled_only=enabled_only)
        except Exception as e:  # noqa: BLE001 — no table yet / DB down
            logger.warning(f"could not load skill sources: {e}")
            return clones
        for src in sources:
            try:
                clones.append(SkillSourceClone(
                    src.id, src.url, src.ref, src.ref_type, self.library_root
                ))
            except ValueError as e:
                logger.error(f"skipping unusable skill source {src.id}: {e}")
        return clones

    def discard_source_checkout(self, source_id: str) -> bool:
        """Reclaim a deleted source's clone (and its quarantine). Never raises.

        Called after the row is gone, so it can only ever be best-effort — the
        DB delete is authoritative and must not be undone by a filesystem
        failure. `_reclaim_orphan_checkouts` is the backstop for the crash
        window between the two.

        The id is re-validated against the same regex `SkillSourceClone` uses
        even though it comes from a server-minted DB value: this builds a path
        that is then `rmtree`d, and "trusted because of where it came from" is
        not a property that survives a caller being added.
        """
        if not SOURCE_ID_RE.match(source_id or ""):
            logger.error("refusing to reclaim unsafe skill source id %r", source_id)
            return False
        removed = False
        for path in (
            self.library_root / source_id,
            self.library_root / f"{source_id}{QUARANTINE_SUFFIX}",
        ):
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                    removed = True
                    logger.info("reclaimed skills checkout %s", path)
            except OSError as e:  # noqa: PERF203 — two paths, not a hot loop
                logger.warning("could not reclaim skills checkout %s: %s", path, e)
        return removed

    def _reclaim_orphan_checkouts(self) -> List[str]:
        """Remove per-source checkouts no `skill_sources` row points at.

        The backstop to `discard_source_checkout`: a crash between the row
        delete and the directory removal, or a pre-fix install that has been
        accumulating clones through add/remove cycles, leaves directories with
        no reclamation path short of shell access.

        **Fail-CLOSED on the row read.** A DB error must reclaim nothing — a
        sweep that treats "I could not read the sources" as "there are no
        sources" deletes the entire library (#1638/#1644's lesson: the
        destructive branch is the one that ships green). Only names matching the
        server-minted source-id shape are considered at all, so the legacy
        pre-ent#237 `.git` checkout, `_adopt_legacy_clone`'s staging directory
        and anything else an operator put here are structurally out of scope.
        Logs what it reclaims, per #1644.
        """
        try:
            known = {s.id for s in db.list_skill_sources()}
        except Exception:  # noqa: BLE001 — fail closed, reclaim nothing
            logger.warning(
                "skipping skills checkout reclamation: could not load sources",
                exc_info=True,
            )
            return []
        reclaimed: List[str] = []
        try:
            entries = list(self.library_root.iterdir())
        except OSError:
            return reclaimed
        for entry in entries:
            if not entry.is_dir():
                continue
            source_id = (
                entry.name[:-len(QUARANTINE_SUFFIX)]
                if entry.name.endswith(QUARANTINE_SUFFIX)
                else entry.name
            )
            if not SOURCE_ID_RE.match(source_id) or source_id in known:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            reclaimed.append(entry.name)
        if reclaimed:
            logger.info(
                "reclaimed %d orphaned skills checkout(s): %s",
                len(reclaimed), ", ".join(sorted(reclaimed)),
            )
        return reclaimed

    def _source_names(self) -> Dict[str, str]:
        try:
            return {s.id: s.name for s in db.list_skill_sources()}
        except Exception:  # noqa: BLE001
            return {}

    def _resolution(self) -> Dict[str, Dict[str, Any]]:
        """Map every available skill name to the source that WINS it.

        Custom-wins precedence (ent#237 AC#4): `_clones` yields sources in
        resolution order, so the FIRST source offering a name owns it and every
        later one is recorded as shadowed. The shadow list is what the UI
        surfaces — AC#4 requires the conflict be visible, never a silent
        overwrite, and a bare "first wins" with no record is exactly the silent
        overwrite it forbids.
        """
        names = self._source_names()
        resolved: Dict[str, Dict[str, Any]] = {}
        for clone in self._clones(enabled_only=True):
            for name in clone.skill_names():
                entry = resolved.get(name)
                if entry is None:
                    resolved[name] = {
                        "clone": clone,
                        "source_id": clone.source_id,
                        "source_name": names.get(clone.source_id, clone.source_id),
                        "shadowed_by": [],
                    }
                else:
                    entry["shadowed_by"].append({
                        "source_id": clone.source_id,
                        "source_name": names.get(clone.source_id, clone.source_id),
                    })
        return resolved

    def _resolve_one(self, skill_name: str) -> Optional[Dict[str, Any]]:
        """Resolve a single name. Applies the name regex FIRST.

        Every path that turns a name into a filesystem path or an in-container
        exec goes through here or `_skill_dir`, so the regex cannot be skipped
        by a caller that only wants the owning source.
        """
        if not pkg.validate_skill_name(skill_name):
            return None
        return self._resolution().get(skill_name)

    def _library_fingerprint(self, clones: Optional[List["SkillSourceClone"]] = None) -> Optional[str]:
        """Cache key over every enabled source's current commit.

        None when there are no sources, which disables caching rather than
        caching an empty list under a stable key.
        """
        clones = self._clones(enabled_only=True) if clones is None else clones
        if not clones:
            return None
        parts = [f"{c.source_id}:{c.current_commit() or 'none'}" for c in clones]
        return "|".join(sorted(parts))

    # =========================================================================
    # Library Sync Operations
    # =========================================================================

    def sync_library(self, source_id: Optional[str] = None) -> Dict[str, Any]:
        """Sync every enabled source, or just one.

        Per-source outcomes are reported individually and one failure never
        aborts the others — with several sources configured, a single
        unreachable repo must not stop a healthy one from updating. The
        aggregate `success` is True when at least one source synced, so a fleet
        with one broken custom repo still reports a usable library.
        """
        self._adopt_legacy_clone()

        try:
            sources = db.list_skill_sources(enabled_only=True)
        except Exception:  # noqa: BLE001
            # `error` is returned verbatim as an HTTP `detail` by both sync
            # routes, so nothing derived from the exception object goes in it
            # (CodeQL py/stack-trace-exposure, flagged on PR #1901). The full
            # exception — the part an operator actually debugs from — is logged.
            logger.exception("could not load skill sources")
            return {"success": False, "error": "could not load skill sources"}

        if source_id is not None:
            sources = [s for s in sources if s.id == source_id]
            if not sources:
                return {
                    "success": False,
                    "error": "skill source not found or disabled",
                }

        if not sources:
            return {
                "success": False,
                "error": "No skill sources configured",
                "hint": "Add a skills source in Settings → Agents",
                "sources": [],
            }

        # ent#236: serialize clone/pull across workers. Returned as `busy`, NOT
        # as a failure — a contended manual click must not overwrite the panel's
        # status with "Last sync failed" when nothing actually failed.
        #
        # ent#237 keeps ONE lock covering ALL sources rather than a lock per
        # source. Per-source locking would let two workers interleave over
        # different sources and each publish a merged listing built from a
        # half-updated set of checkouts — and the listing, the cache
        # invalidation and the durable status below are all library-wide, not
        # per-source. Sync is a periodic background job; serializing the whole
        # sweep costs nothing that matters.
        sync_token = self._acquire_sync_lock()
        if sync_token is False:
            return {
                "success": False,
                "busy": True,
                "error": "A skills library sync is already running",
            }
        try:
            return self._sync_sources_locked(
                sources, single_source=source_id is not None
            )
        finally:
            self._release_sync_lock(sync_token)

    def _acquire_sync_lock(self):
        """Ownership-checked SETNX lock around the shared library clone (#1920).

        Returns a held ``SingleFlightLock`` when acquired, ``None`` when Redis
        is unavailable (fail-open — a single-worker dev box must still be able
        to sync), or ``False`` when another sync holds it. Keep the
        ``_redis_lib``/``_REDIS_URL`` guard so a box with no redis / unset URL
        fails open cleanly instead of crashing on the client build.
        """
        if _redis_lib is None or not _REDIS_URL:
            return None
        try:
            lock = SingleFlightLock(
                _SYNC_LOCK_KEY, _SYNC_LOCK_TTL_SECONDS, client=self._redis_client()
            )
        except Exception as e:  # noqa: BLE001 — redis down → proceed best-effort
            logger.warning(f"skills sync lock unavailable: {e}")
            return None
        # acquire() handles SETNX errors internally (fail-open → proceed); a
        # real busy holder returns False, which the caller checks by identity.
        return lock if lock.acquire() else False

    def _release_sync_lock(self, lock) -> None:
        """Ownership-checked compare-and-delete: only our own token releases.
        No-op for the ``None`` (fail-open) / ``False`` (busy) sentinels."""
        if isinstance(lock, SingleFlightLock):
            lock.release_if_owned()

    def _sync_sources_locked(
        self, sources: List[Any], single_source: bool = False
    ) -> Dict[str, Any]:
        """The git half of `sync_library`, run under the cross-worker lock.

        `sources` arrives already resolved and filtered by the caller —
        re-listing it here would re-query rows that may have changed after the
        lock was taken, so the set that is synced would not be the set that was
        admitted (ent#236's rationale, kept per-source by ent#237).

        Each admitted row IS re-read by id once the lock is held (#5017): its
        commit is the comparison base, and a row read before the lock can be a
        sync behind. Two workers that both found a never-synced source at
        start-up would otherwise both clone it, the second against a stale
        `None` commit, and report the library moved twice — a second fleet
        sweep. (Each sync still writes its own audit row; the re-read does not
        prevent that.) The set stays the admitted one; only each member's
        bookkeeping is fresh.

        `single_source` is the caller's INTENT, not `len(sources) == 1`: a
        full sweep of an install that happens to have one source is still a
        full sweep, and must still reclaim orphans.
        """
        github_pat = get_github_pat()
        # GitLab sources clone with their own credential, never the GitHub PAT
        # (and the GitHub PAT never reaches gitlab.com): `_auth_pat_for` routes
        # by the parsed host.
        gitlab_pat = get_gitlab_pat()
        results: List[Dict[str, Any]] = []

        # Reclaim checkouts of sources that no longer exist. Only on a FULL
        # sweep: a single-source sync must not reach outside the source it was
        # asked about, and the scheduled auto-sync is a full sweep, so a leaked
        # directory is picked up within one interval anyway. Runs under the
        # sync lock so it cannot race a concurrent clone into the same path.
        if not single_source:
            self._reclaim_orphan_checkouts()

        for src in sources:
            src = self._reread_source(src)
            try:
                clone = SkillSourceClone(
                    src.id, src.url, src.ref, src.ref_type, self.library_root
                )
            except ValueError:
                # Same rule as above: the message is built from the stored row,
                # not from the exception, because it reaches an HTTP response.
                # SkillSourceClone rejects exactly three fields, and the third
                # (source_id) is server-minted — so naming ref/ref_type names
                # everything an operator can actually correct.
                logger.warning(
                    "unusable skill source configuration for %s", src.id, exc_info=True
                )
                msg = (
                    f"unusable source configuration (ref={src.ref!r}, "
                    f"ref_type={src.ref_type!r}) — check the source's branch or tag"
                )
                results.append({
                    "source_id": src.id, "name": src.name,
                    "success": False, "error": msg,
                })
                db.record_skill_source_sync(
                    src.id, success=False, error=msg, **_synced_target(src)
                )
                continue

            try:
                url = validate_skills_library_url(src.url)
            except ValueError:
                logger.warning(
                    "invalid skill source URL for %s: %s", src.id, src.url, exc_info=True
                )
                msg = (
                    "invalid source URL — must be an https://github.com or "
                    "https://gitlab.com repository URL, or owner/repo shorthand"
                )
                results.append({
                    "source_id": src.id, "name": src.name,
                    "success": False, "error": msg,
                })
                db.record_skill_source_sync(
                    src.id, success=False, error=msg, **_synced_target(src)
                )
                continue

            # §21.1.7: the source's own credential wins over the platform
            # token for its host. Read per source, after the lock, and only
            # here: it is write-only everywhere else.
            try:
                source_credential = db.get_skill_source_credential(src.id)
            except Exception:  # noqa: BLE001 — degrade to the platform token
                logger.warning(
                    "could not read the credential of skill source %s", src.id,
                    exc_info=True,
                )
                source_credential = None
            clone_url, source_pat, git_username = self._source_auth(
                url, github_pat, gitlab_pat, source_credential
            )
            logger.info(
                "syncing skill source %s (%s) %s=%s",
                src.name, src.id, src.ref_type, src.ref,
            )
            # ent#236's commit-changed gate, per source. `src.last_commit_sha`
            # is the DURABLE previous value, read from the row before this sync
            # overwrites it — not an in-memory field, so the comparison holds
            # across workers and restarts (a fresh process reading None would
            # otherwise report "changed" and sweep the whole fleet on every
            # backend restart).
            previous_sha = src.last_commit_sha
            outcome = clone.sync(
                clone_url,
                expected_sha=src.last_commit_sha if src.ref_type == "tag" else None,
                github_pat=source_pat,
                git_username=git_username,
            )
            db.record_skill_source_sync(
                src.id,
                success=bool(outcome.get("success")),
                commit_sha=outcome.get("commit_sha"),
                error=outcome.get("error"),
                **_synced_target(src),
            )
            entry = {"source_id": src.id, "name": src.name}
            entry.update(outcome)
            entry["previous_commit_sha"] = previous_sha
            entry["commit_changed"] = bool(
                outcome.get("success")
                and outcome.get("commit_sha")
                and outcome.get("commit_sha") != previous_sha
            )
            results.append(entry)

        # Any source moving invalidates the merged listing.
        self._list_cache = (None, [])
        ok = [r for r in results if r.get("success")]
        if ok:
            self._last_sync = datetime.now(timezone.utc)
            self._last_commit_sha = ok[0].get("commit_sha")

        # ent#236 fires the fleet-wide re-inject only when the library actually
        # moved. With several sources, ANY source moving changes what agents
        # would receive, so the aggregate is an OR — a sweep is idempotent and
        # a missed one leaves the fleet silently stale, which is the failure
        # ent#236 exists to remove.
        commit_changed = any(r.get("commit_changed") for r in results)

        error = None if ok else "; ".join(
            str(r.get("error")) for r in results if r.get("error")
        )
        # Durable status for the Settings panel (ent#236). Written on BOTH
        # branches: a failure path that skipped it would leave the last SUCCESS
        # on screen. `_last_commit_sha` is a library-wide summary field only —
        # per-source truth is `record_skill_source_sync` above.
        self._persist_sync_status(
            bool(ok), error, self._last_commit_sha if ok else None
        )

        skills = self.list_skills()
        return {
            "success": bool(ok),
            "sources": results,
            "synced": len(ok),
            "failed": len(results) - len(ok),
            "skill_count": len(skills),
            "shadowed_count": sum(1 for s in skills if s.get("shadowed_by")),
            "commit_changed": commit_changed,
            # Library-wide summary sha (first successful source), kept because
            # ent#236's consumers use it as a version MARKER for the fleet
            # re-inject report and the audit row's target_id — not as a claim
            # that the library has one commit. Per-source truth is in `sources`,
            # and it is the same value written to the durable status row.
            "commit_sha": self._last_commit_sha if ok else None,
            "last_sync": self._last_sync.isoformat() if self._last_sync else None,
            "error": error,
        }

    @staticmethod
    def _reread_source(src):
        """The row as it is now, under the sync lock (#5017). Falls back to the
        admitted row when the read fails or the row is gone (a deleted source's
        checkout is reclaimed by `_reclaim_orphan_checkouts`)."""
        try:
            fresh = db.get_skill_source(src.id)
        except Exception:  # noqa: BLE001 — the admitted row is still usable
            logger.warning("could not re-read skill source %s", src.id, exc_info=True)
            return src
        return fresh if getattr(fresh, "id", None) == src.id else src

    @staticmethod
    def _normalized_url(url: str) -> str:
        """Absolute, CREDENTIAL-LESS clone URL for a source row.

        ent#615 split this in two. It used to also splice the platform PAT into
        the URL, which put that credential on the backend's git argv and — via
        the `origin` git writes at clone time — at rest in
        `/data/skills-library/*/.git/config`, on the `~/trinity-data` HOST BIND
        MOUNT and therefore in every backup and snapshot. The PAT now travels
        in the git child's environment (`_auth_pat_for` decides whether it
        travels at all, and `SkillSourceClone.sync` carries it).

        What remains here is normalisation. Shorthand (`owner/repo`,
        `github.com/owner/repo`) becomes an absolute https URL, and telling
        those two shorthands apart is done by PARSING rather than by
        `url.startswith("github.com/")` — a host prefix test is the same class
        of check as the `"github.com" in url` substring test CodeQL flagged on
        PR #1901 (satisfied by `https://evil.com/?x=github.com`), and keeping
        ONE way to answer "which host is this" is what stops the two answers
        from drifting apart.
        """
        if "://" in url:
            absolute = url
        else:
            # Scheme-less: either "<host>/owner/repo" or the bare "owner/repo".
            # A first segment that PARSES to a known GitHub host is a host;
            # anything else (including a lookalike) is treated as an owner name
            # and lands under github.com, where the splice check below applies.
            shorthand = urlparse(f"https://{url}")
            host = (shorthand.hostname or "").lower()
            if host in ALLOWED_SKILLS_LIBRARY_HOSTS or host == GITLAB_SKILLS_LIBRARY_HOST:
                absolute = f"https://{url}"
            else:
                absolute = f"https://github.com/{url}"

        return absolute

    def _clone_target(
        self, url: str, github_pat: Optional[str], gitlab_pat: Optional[str] = None
    ) -> tuple:
        """``(clone_url, pat)`` for one source — the two halves, composed.

        The composition carries one rule the halves cannot: **when we are going
        to send a credential, the URL must not carry one.** A source row may
        hold userinfo of its own (`_adopt_legacy_clone` writes rows with no
        validation, and `reject_embedded_credentials` only guards NEW writes),
        and git would then send BOTH — libcurl's basic auth from the URL and
        our `http.extraHeader` — which is the double-credential shape ent#347
        documented as *rejected*, just spelled differently.

        When we are NOT sending one, the stored userinfo is left exactly as it
        is: for a row whose own token is the only credential it has, stripping
        it would be this issue's own cardinal sin — removing a credential
        without a replacement — applied to the skills library.
        """
        # Resolved through `self`, not the class: `_normalized_url` is the seam
        # a test overrides per instance to let a local fixture repo path
        # through, and a `cls.`-qualified call would silently bypass it.
        clone_url, pat, _ = self._source_auth(url, github_pat, gitlab_pat, None)
        return clone_url, pat

    def _source_auth(
        self,
        url: str,
        github_pat: Optional[str],
        gitlab_pat: Optional[str],
        credential: Optional[Dict[str, str]],
    ) -> Tuple[str, str, str]:
        """``(clone_url, token, username)`` for one source (§21.1.7).

        Precedence: the source's own credential, else the platform token for
        the URL's host (`_auth_pat_for`), else anonymous. The source's
        credential is sent only when the URL is on an allowed host AND that
        host is the one the credential was saved for (the host is sealed in
        its envelope), so a row repointed by a writer that skipped
        `update_source` still cannot carry one host's token to another. The
        username is the credential's own (a deploy token's generated name) or
        the host default (`_git_username_for`). `_clone_target`'s rule holds:
        when a credential is sent, the URL carries none.
        """
        clone_url = self._normalized_url(url)
        username = self._git_username_for(clone_url)
        host = skills_library_credential_host(clone_url)
        if (
            credential
            and credential.get("token")
            and skills_library_host_kind(clone_url) is not None
            and host
            and credential.get("host") == host
        ):
            pat = credential["token"]
            username = credential.get("username") or username
        else:
            pat = self._auth_pat_for(clone_url, github_pat, gitlab_pat)
        if pat:
            clone_url = strip_url_credentials(clone_url)
        return clone_url, pat, username

    @staticmethod
    def _auth_pat_for(
        url: str, github_pat: Optional[str], gitlab_pat: Optional[str] = None
    ) -> str:
        """The token to hand git for ``url`` — empty for any host that is not ours.

        The other half of the ent#615 split, and it keeps PR #1901's property:
        the host is decided by PARSING and matched EXACTLY against the same
        allowlist the SSRF guard uses (`skills_library_host_kind`), so each
        credential is only ever offered to the host it belongs to: the GitHub
        PAT to github.com, the GitLab token to gitlab.com, never across, and
        nothing to any other host. Moving the credential from the URL to the
        environment does not weaken that — an `http.extraHeader` is sent to
        whatever host git connects to, so the decision still has to be made
        here.
        """
        kind = skills_library_host_kind(url)
        if kind == "github":
            return github_pat or ""
        if kind == "gitlab":
            return gitlab_pat or ""
        return ""

    @staticmethod
    def _git_username_for(url: str) -> str:
        """The HTTPS basic-auth username that pairs with ``url``'s token.

        GitLab accepts a personal/project/group access token as the password
        with the username ``oauth2``; GitHub's convention is
        ``x-access-token`` (the long-standing default of ``git_auth_env``).
        """
        if skills_library_host_kind(url) == "gitlab":
            return "oauth2"
        return "x-access-token"

    def _adopt_legacy_clone(self) -> Optional[str]:
        """Migrate a pre-ent#237 single-repo install into the source model.

        AC#6 (kept per vybe 2026-07-30): an existing install keeps working with
        zero admin action. The old `skills_library_url` setting becomes a
        regular CUSTOM source — custom, not default, so precedence keeps
        preferring it over the community catalog the operator never chose.

        DB row and clone move together, in that order: the row is written
        first, so a crash between the two leaves a source whose next sync
        simply re-clones. The reverse order would move the checkout somewhere
        no row points at — an orphan nothing ever cleans up. Idempotent and
        fail-soft; a failure here must never block a sync of already-migrated
        sources.

        The `skills_library_url` setting is DELETED once adoption succeeds, so
        this is a genuine one-way migration. Leaving it in place would make the
        setting a read-time default that re-creates the source on the next sync
        after an admin deliberately deleted it — the same resurrection trap the
        fresh-install seed is a row precisely to avoid (#1638's lesson). Nothing
        else reads the key after ent#237, so consuming it strands no consumer.
        """
        legacy_git = self.library_root / ".git"
        try:
            url = get_skills_library_url()
        except Exception:  # noqa: BLE001
            return None
        # #3246: a refusal row is live only while the setting still names its
        # URL — a removed or changed setting ends the rows it no longer backs.
        self._reconcile_adoption_alerts(url)
        if not url:
            return None

        # ent#346: validate at the SINK, with the same pair the write routes use
        # (`routers/skills.py`). This function creates a `skill_sources` row from
        # a settings string, so it is a source-creation path in every sense
        # except that it checked nothing.
        #
        # `reject_embedded_credentials` matters on its own account: a URL
        # carrying a PAT would be laundered into a durable row and read back by
        # anything that lists sources (the ent#334 disclosure).
        try:
            # #2763: ASSIGN the return. `validate_skills_library_url` is a
            # validator AND a normalizer — it turns `github.com/o/r` into
            # `https://github.com/o/r` — and `routers/skills.py` uses it as one
            # when it stores a source. Discarding it here meant the match below
            # compared a NORMALIZED stored url against a RAW setting value, so
            # the same repository written two ways never matched and this
            # install alerted on every sync forever (#2744 is that flood).
            #
            # Validate the ORIGINAL for credentials — `reject_embedded_credentials`
            # must see what was actually written, not a form we produced.
            normalized_url = validate_skills_library_url(url)
            reject_embedded_credentials(url)
        except ValueError as e:
            # Refuse, and SAY SO. A bare `logger.warning` — what every failure
            # here used to get — leaves an operator watching a skills library
            # that silently never migrates.
            self._record_adoption_failure(url, f"legacy skills-library URL rejected: {e}")
            return None

        try:
            # The guard this replaces read `if <two db calls>: pass` — the calls
            # were made and the result thrown away, so adoption ran
            # unconditionally on every sync of every install, forever. That is
            # what let a URL written AFTER ent#237 still become a source on a
            # fully-configured fleet, which is the whole exploit chain.
            #
            # Adoption is now what the docstring above always claimed: a
            # migration for an install not yet migrated. Once any source exists
            # the install is on the source model, and the legacy key is no
            # longer a migration input — it is an unvalidated back door.
            # #2763: normalize BOTH sides. Sources exist in both forms on a
            # live install — the bundled default is seeded from a bare literal
            # (`config.py`'s TRINITY_DEFAULT_SKILL_SOURCE, no scheme) while one
            # created through `POST /api/skills/sources` is stored normalized —
            # so normalizing only the setting would still miss half the fleet.
            #
            # This CANNOT weaken ent#346: a match returns an existing id and
            # creates no row, so it is the no-op branch. The grant branch below
            # (`count_skill_sources() == 0` -> `create_skill_source`) is
            # untouched, and a key naming a genuinely different repo still
            # falls through to the refusal exactly as before. Normalizing
            # removes false positives from the detector; it does not widen what
            # may be granted.
            existing = [s for s in db.list_skill_sources()
                        if _same_skills_repo(s.url, normalized_url)]
            if existing:
                self._clear_adoption_alert(url)
                return existing[0].id

            if db.count_skill_sources() > 0:
                self._record_adoption_failure(
                    url,
                    "legacy skills_library_url ignored: this install already has "
                    "skills sources, so it is past migration. Add the repo via "
                    "POST /api/skills/sources if it is wanted (ent#346).",
                    # Not a failure: the designed resting state of a migrated
                    # install whose legacy key lingers. `sync_library` re-enters
                    # this on EVERY sync, unattended under ent#236 auto-sync, so
                    # a timestamped id at `high` meant one permanent
                    # operator-unclearable row per sync, forever (#2744).
                    steady_state=True,
                )
                return None

            branch = get_skills_library_branch() or "main"
            source = db.create_skill_source(
                name="Migrated library",
                url=url,
                ref=branch,
                ref_type="branch",   # the legacy setting tracked a branch
                is_default=False,
                created_by="migration:ent237",
            )
        except Exception as e:  # noqa: BLE001
            self._record_adoption_failure(url, f"legacy skills-library adoption failed: {e}")
            return None

        if legacy_git.exists():
            target = self.library_root / source.id
            try:
                if not target.exists():
                    staging = self.library_root.parent / f".skills-migrate-{source.id}"
                    # Move the whole old checkout aside, then into place under
                    # the root it used to BE — a direct rename into a child of
                    # itself is not a valid move.
                    os.rename(self.library_root, staging)
                    self.library_root.mkdir(parents=True, exist_ok=True)
                    os.rename(staging, target)
                    logger.info(
                        "adopted legacy skills clone into source %s", source.id
                    )
            except OSError as e:
                # The row survives; the next sync clones fresh into the subdir.
                logger.warning(f"could not move legacy skills clone: {e}")

        # Consume the setting — see the one-way-migration note above. Best-effort:
        # a failure here leaves a harmless duplicate-suppressed re-adoption on
        # the next sync (the `existing` check above), never a broken migration.
        try:
            db.delete_setting("skills_library_url")
            db.delete_setting("skills_library_branch")
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "adopted skills_library_url into source %s but could not clear "
                "the legacy setting (%s); it will be re-checked next sync",
                source.id, e,
            )

        self._clear_adoption_alert(url)
        logger.info("migrated skills_library_url into skill source %s", source.id)
        return source.id

    # #3246: the legacy adoption refusal is one platform condition per URL.

    @staticmethod
    def _adoption_alert_key(url: Any) -> str:
        """`sha256(url)[:12]` over the RAW value — never the URL itself (a raw
        URL is a conflict key that could carry a PAT). Raises on a non-str
        setting value; every caller is inside a try."""
        return hashlib.sha256(url.strip().encode()).hexdigest()[:12]

    def _clear_adoption_alert(self, url: Any) -> None:
        """Adoption succeeded (or the URL already names a source): end the
        URL's refusal row as the platform. Never raises."""
        from services import platform_alerts
        try:
            platform_alerts.clear(RECONCILE_ALARM_AGENT_NAME, "skills_legacy_adoption",
                                  self._adoption_alert_key(url))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"could not clear skills adoption alarm: {e}")

    def _reconcile_adoption_alerts(self, url: Any) -> None:
        """End every refusal row whose URL is no longer the setting. Never raises."""
        from services import platform_alerts
        try:
            live = [self._adoption_alert_key(url)] if url else []
            platform_alerts.reconcile(RECONCILE_ALARM_AGENT_NAME, "skills_legacy_adoption", live)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"could not reconcile skills adoption alarms: {e}")

    # -------------------------------------------------------------------------
    # Durable sync status (ent#236)
    # -------------------------------------------------------------------------

    def _persist_sync_status(
        self, success: bool, error: Optional[str], commit_sha: Optional[str]
    ) -> None:
        """Record the outcome of one sync. Never raises.

        Written on BOTH branches: the AC is that a failure surfaces honestly in
        Settings, and a failure path that skips the write would leave the last
        SUCCESS on screen — the silent-failure mode this exists to remove.
        """
        try:
            db.set_setting(
                SKILLS_LAST_SYNC_KEY,
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            )
            db.set_setting(SKILLS_LAST_STATUS_KEY, "success" if success else "failed")
            # PAT scrub before this string becomes DURABLE, admin-rendered state.
            # `_git_clone`/`_git_pull` scrub their own stderr, but `sync_library`'s
            # outer `except Exception as e` passes a raw `str(e)` — and the
            # authenticated remote URL is an argument in the `subprocess.run`
            # command list, so an unexpected OSError can stringify the token
            # straight into `system_settings` and the Settings panel. Same idiom
            # the git helpers already use; canary G-04's lesson is that durable
            # operator-visible state is exactly where secrets must not land.
            db.set_setting(
                SKILLS_LAST_ERROR_KEY,
                "" if success else _scrub_pat(str(error or ""))[:_SYNC_ERROR_MAX_CHARS],
            )
            if commit_sha:
                db.set_setting(SKILLS_LAST_COMMIT_KEY, commit_sha)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"could not persist skills library sync status: {e}")

    # =========================================================================
    # Skill Discovery Operations
    # =========================================================================

    def list_skills(self) -> List[Dict[str, Any]]:
        """
        List every available skill, merged across sources (ent#237).

        Each entry carries the parsed frontmatter contract (ent#183) —
        automation, user_invocable, requires — plus package metadata
        (multi_file, file_count, size_bytes, version) and, new here, its
        provenance: `source_id`, `source_name`, and `shadowed_by`.

        `shadowed_by` is non-empty when a LOWER-precedence source also ships
        this name. The winning entry is listed once, carrying the losers — so
        the UI can show the conflict (AC#4: never a silent overwrite) without a
        second lookup. The shadowed copies are deliberately NOT separate list
        entries: they are unreachable, and listing them as installable would
        offer a choice the flat `.claude/skills/<name>/` namespace cannot honour.
        """
        # Cache key spans EVERY enabled source's commit, never the worker-local
        # _last_commit_sha: under --workers 2 another worker's sync moves a
        # shared clone while this worker's remembered SHA still matches its own
        # cache — it would serve a stale list indefinitely. One cheap
        # `git rev-parse` per source per call; the cache skips the walk+parse.
        clones = self._clones(enabled_only=True)
        fingerprint = self._library_fingerprint(clones)
        cached_fingerprint, cached = self._list_cache
        if fingerprint is not None and cached_fingerprint == fingerprint and cached:
            return cached

        names = self._source_names()
        # Per-source tree SHAs, fetched once per source rather than per skill.
        tree_shas: Dict[str, Dict[str, str]] = {}
        resolved: Dict[str, Dict[str, Any]] = {}

        for clone in clones:
            source_label = names.get(clone.source_id, clone.source_id)
            for name in clone.skill_names():
                if name in resolved:
                    # Lower precedence — record the conflict and move on.
                    resolved[name]["shadowed_by"].append({
                        "source_id": clone.source_id,
                        "source_name": source_label,
                    })
                    continue
                if clone.source_id not in tree_shas:
                    tree_shas[clone.source_id] = clone.tree_shas()
                skill_file = (clone.skill_dir(name) or Path("/nonexistent")) / "SKILL.md"
                if not skill_file.exists():
                    continue
                info = self._parse_skill_info(clone, name, skill_file)
                info["version"] = tree_shas[clone.source_id].get(name)
                info["source_id"] = clone.source_id
                info["source_name"] = source_label
                info["shadowed_by"] = []
                resolved[name] = info

        skills = sorted(resolved.values(), key=lambda s: s["name"])
        if fingerprint is not None:
            self._list_cache = (fingerprint, skills)
        return skills

    def _skill_dir(self, skill_name: str) -> Optional[Path]:
        """Resolve the WINNING source's directory for a skill name.

        TWO independent guards, because skill names arrive from URL paths and
        from persisted assignments: the name regex (`validate_skill_name`) and a
        realpath containment check. The containment check is the one that still
        holds if the regex is ever loosened.

        ent#237 moved the containment check into `SkillSourceClone.skill_dir`,
        so it is applied against the OWNING source's root. Checking against a
        shared root would let a symlink in one source's tree resolve into
        another's checkout and still pass — an escape route that did not exist
        while there was a single clone.
        """
        entry = self._resolve_one(skill_name)
        if entry is None:
            return None
        return entry["clone"].skill_dir(skill_name)

    def _skill_files(
        self, clone: "SkillSourceClone", skill_name: str
    ) -> List[Dict[str, Any]]:
        """Walk a skill dir in a GIVEN source, litter-excluded.

        Takes the clone explicitly rather than re-resolving: the caller is
        mid-iteration over sources and may be describing a skill that is NOT
        the winner (or is being read during a sync that would resolve
        differently), so re-resolving here would silently describe a different
        source's copy than the one being listed.
        """
        skill_dir = clone.skill_dir(skill_name)
        files: List[Dict[str, Any]] = []
        if skill_dir is None or not skill_dir.is_dir():
            return files
        for candidate in sorted(skill_dir.rglob("*")):
            # lstat-order guards: never follow symlinks out of the skill dir.
            if candidate.is_symlink() or not candidate.is_file():
                continue
            rel = candidate.relative_to(skill_dir).as_posix()
            parts = tuple(rel.split("/"))
            if pkg._is_excluded(parts):
                continue
            stat = candidate.stat()
            files.append({
                "path": rel,
                "size": stat.st_size,
                "executable": bool(stat.st_mode & 0o111),
            })
        return files

    def _parse_skill_info(
        self, clone: "SkillSourceClone", skill_name: str, skill_file: Path
    ) -> Dict[str, Any]:
        """
        Parse skill information from SKILL.md + directory metadata.

        Extracts the frontmatter contract (hardened, tolerant — see
        skill_packaging). A skill without a frontmatter `description:` has
        none (trinity-enterprise#584). The clone is explicit for the same
        reason as `_skill_files`.
        """
        # The SOURCE-layout root (ent#332) — display/provenance only; the
        # agent-side destination is always .claude/skills/<name>/. A None
        # clone (the pure-parse backward-compat contract) reads as legacy.
        rel_root = clone.skills_rel_root() if clone is not None else ".claude/skills"
        info: Dict[str, Any] = {
            "name": skill_name,
            "description": None,
            "path": f"{rel_root}/{skill_name}/SKILL.md",
            "automation": None,
            "user_invocable": True,
            "allowed_tools": None,
            "requires": {"packages": [], "binaries": [], "env": []},
            "multi_file": False,
            "file_count": 0,
            "size_bytes": 0,
            "contract_warnings": [],
            # #672 lifecycle: derived on every parse, never persisted.
            "deprecated": False,
            "superseded_by": None,
            # trinity-enterprise#753: `recommended` gates it by default where assigned.
            "approval": None,
            # trinity-enterprise#660: narrows the Skills lists, nothing else reads it.
            "category": None,
        }

        try:
            content = skill_file.read_text(errors="replace")
            frontmatter, fm_warning = pkg.parse_frontmatter(content)
            contract, warnings = pkg.extract_contract(frontmatter)
            if fm_warning:
                warnings = [fm_warning] + warnings
            info.update({
                "description": contract["description"],
                "automation": contract["automation"],
                "user_invocable": contract["user_invocable"],
                "allowed_tools": contract["allowed_tools"],
                "requires": contract["requires"],
                "contract_warnings": warnings,
                "deprecated": contract["deprecated"],
                "superseded_by": contract["superseded_by"],
                "approval": contract["approval"],
                "category": contract["category"],
            })

            # trinity-enterprise#584: no description is guessed from the body.
            # The old first-line fallback disagreed with every other surface
            # (the agent server has none) and, for frontmatter without a
            # description, picked the frontmatter's own `name: x` line.

            files = self._skill_files(clone, skill_name)
            info["file_count"] = len(files)
            info["size_bytes"] = sum(f["size"] for f in files)
            info["multi_file"] = len(files) > 1

        except Exception as e:
            logger.warning(f"Failed to parse skill info for {skill_name}: {e}")

        return info

    def get_skill(self, skill_name: str) -> Optional[Dict[str, Any]]:
        """
        Get full details for a specific skill (from the source that wins it).

        Returns:
            Skill info dict with full content and file list, or None if not found
        """
        entry = self._resolve_one(skill_name)
        if entry is None:
            return None
        clone = entry["clone"]
        skill_dir = clone.skill_dir(skill_name)
        if skill_dir is None:
            return None
        skill_file = skill_dir / "SKILL.md"

        if not skill_file.exists():
            return None

        try:
            content = skill_file.read_text(errors="replace")
            info = self._parse_skill_info(clone, skill_name, skill_file)
            info["version"] = clone.tree_shas().get(skill_name)
            info["content"] = content
            info["files"] = self._skill_files(clone, skill_name)
            info["source_id"] = entry["source_id"]
            info["source_name"] = entry["source_name"]
            info["shadowed_by"] = entry["shadowed_by"]
            return info
        except Exception as e:
            logger.error(f"Failed to read skill {skill_name}: {e}")
            return None

    # =========================================================================
    # Library Status
    # =========================================================================

    @staticmethod
    def _checkout_behind(src) -> bool:
        """Does this enabled source owe a sync to its row's current target? (#5017)

        No commit recorded for the row's target means one of two things, and
        both are behind:

        * a retarget — an admin ref edit, or the ent#529 boot follow — voided
          `last_commit_sha` but left the old checkout on disk, so the listing
          keeps serving the previous tag's skills until a sync;
        * the source was never synced at all — the seeded default on a fresh
          install, or an admin-added source — so it contributes no skills, and
          anything that assigns library skills by name assigns none of them.

        A disabled source owes nothing: it is out of the listing either way.
        """
        return bool(src.enabled and not src.last_commit_sha)

    def sources_behind(self) -> List[str]:
        """Ids of enabled sources that owe a sync to their row's target (#5017)."""
        return [
            src.id for src in db.list_skill_sources(enabled_only=True)
            if self._checkout_behind(src)
        ]

    def get_library_status(self) -> Dict[str, Any]:
        """
        Get the current status of the skills library (ent#237: per source).

        `configured` now means "at least one source exists", and the legacy
        top-level `url`/`branch`/`commit_sha` fields are kept — populated from
        the FIRST source in resolution order — so the pre-ent#237 MCP tool and
        Settings panel keep rendering while they migrate to `sources`.
        """
        try:
            sources = db.list_skill_sources()
        except Exception as e:  # noqa: BLE001 — pre-migration / DB down
            logger.warning(f"could not load skill sources for status: {e}")
            sources = []

        clones = {c.source_id: c for c in self._clones(enabled_only=False)}
        skills = self.list_skills() if sources else []

        source_status = []
        for src in sources:
            clone = clones.get(src.id)
            cloned = bool(clone and (clone.path / ".git").exists())
            # #5017: `never` beside a ref that looks current hid a checkout
            # still on the previous target, and on a fresh install a library
            # with no skills that nothing was going to sync. `failed` stays as
            # it is — the error is the more useful thing to show — with the
            # flag beside it (the start-up retry is still trying).
            sync_pending = self._checkout_behind(src)
            sync_status = src.last_sync_status
            if sync_pending and sync_status in (None, "never"):
                sync_status = "pending"
            source_status.append({
                "id": src.id,
                "name": src.name,
                # ent#334: stripped HERE, not only in the REST projection.
                # `SkillSourcesPanel.vue` renders this straight onto the admin
                # route, and `GET /skills/sources` returns this dict verbatim —
                # so the service is the only place that covers every consumer.
                # Rows predating `reject_embedded_credentials`, and the
                # legacy-adoption path (which validates nothing), still carry
                # `https://<token>@host/...`.
                "url": strip_url_credentials(src.url),
                "ref": src.ref,
                "ref_type": src.ref_type,
                "is_default": src.is_default,
                "enabled": src.enabled,
                "priority": src.priority,
                "cloned": cloned,
                # ent#332: the resolved per-source layout root — null until the
                # source has actually been cloned (honest, not a guess).
                "skills_root": clone.skills_rel_root() if cloned else None,
                "layout_conflict": bool(clone.dual_layout) if cloned else False,
                "last_sync": src.last_sync_at.isoformat() if src.last_sync_at else None,
                "last_sync_status": sync_status,
                "sync_pending": sync_pending,
                "commit_sha": src.last_commit_sha,
                "last_error": src.last_error,
                # trinity-enterprise#529: whether the boot follow still moves
                # this row, and its latest move (the Settings → Library line).
                "follows_bundled_pin": src.follows_bundled_pin,
                "followed_from_ref": src.followed_from_ref,
                "followed_at": src.followed_at.isoformat() if src.followed_at else None,
                # §21.1.7: whether the source clones with its own credential.
                # The credential itself is write-only and never emitted.
                # getattr: status must never 500 the panel over a row stand-in
                # (or a row read before the column existed).
                "has_credential": bool(getattr(src, "has_credential", False)),
                # Skills this source actually WINS — what the operator can use
                # from it, which is the number that matters when two sources
                # overlap. Its total shipped count is on the source detail.
                "skill_count": sum(
                    1 for s in skills if s.get("source_id") == src.id
                ),
            })

        # ent#236: the DURABLE row wins over the per-process field. Under
        # `--workers 2` the worker answering this request is usually not the one
        # that synced, and the auto-sync loop runs on a single leader worker —
        # reading memory first would report "never synced" from every follower.
        # ent#237 keeps these library-wide: per-source truth is on each entry of
        # `sources` below, and these three summarise the last sweep as a whole,
        # which is what the Settings panel's header reports.
        try:
            stored_sync = db.get_setting_value(SKILLS_LAST_SYNC_KEY, None)
            last_status = db.get_setting_value(SKILLS_LAST_STATUS_KEY, None)
            last_error = db.get_setting_value(SKILLS_LAST_ERROR_KEY, None) or None
        except Exception:  # noqa: BLE001 — status must never 500 the panel
            stored_sync = last_status = last_error = None

        first = source_status[0] if source_status else {}
        # Second emitter of the same value (ent#334). Stripped again rather
        # than trusted to be clean via `first`: the two are edited
        # independently, and `strip_url_credentials` is idempotent. The
        # `if` preserves the no-sources `None` — coercing it to `""` would
        # silently change what an unconfigured install reports.
        first_url = first.get("url")
        first_url = strip_url_credentials(first_url) if first_url else first_url
        return {
            "configured": bool(sources),
            "sources": source_status,
            "source_count": len(sources),
            "enabled_source_count": sum(1 for s in sources if s.enabled),
            "skill_count": len(skills),
            "multi_file_count": sum(1 for s in skills if s.get("multi_file")),
            "shadowed_count": sum(1 for s in skills if s.get("shadowed_by")),
            "last_sync": stored_sync
            or (self._last_sync.isoformat() if self._last_sync else None),
            "last_sync_status": last_status,
            "last_sync_error": last_error,
            # Legacy single-library fields (deprecated, first source wins).
            "url": first_url,
            "branch": first.get("ref"),
            "cloned": any(s["cloned"] for s in source_status),
            "commit_sha": first.get("commit_sha"),
            # trinity-enterprise#692: the last fleet re-inject's report. The
            # full blob (per-agent `failures` included) reaches only the admin
            # `GET /skills/sources`; the open status route projects it to
            # counts through `FleetReinjectSummary`.
            "last_fleet_reinject": _read_last_fleet_reinject(),
        }

    # =========================================================================
    # Injection lock (cross-worker, fail-open — the compat_fix pattern)
    # =========================================================================

    def _redis_client(self):
        """One cached client per service instance — acquire runs per injection
        and must not churn a fresh connection pool each time."""
        if getattr(self, "_redis", None) is None:
            self._redis = _redis_lib.from_url(_REDIS_URL, decode_responses=True)
        return self._redis

    def _acquire_inject_lock(self, agent_name: str):
        """Ownership-checked SETNX lock (#1920) serialising injections (start ×
        manual sync race) and the CLAUDE.md read-modify-write. Deliberately
        OUTSIDE the agent:* namespace (compat_fix precedent) — a short-TTL lock
        has no lifecycle to register in the #1560 keyspace registry. Redis down
        / no client → fail open (None).

        TTL must exceed the worst-case injection (one restore attempt alone is
        up to _RESTORE_TIMEOUT, ×2 with the repair retry, × N skills) — a lock
        that expires mid-injection evaporates exactly in the slow case it
        exists for. The shared primitive mints a unique per-acquire token, so
        release can never delete a successor's lock after an expiry.

        Returns a held ``SingleFlightLock``; raises ``SkillInjectionBusy`` when
        another injection holds it (the callers rely on that signal).
        """
        if _redis_lib is None or not _REDIS_URL:
            return None
        try:
            lock = SingleFlightLock(
                f"skill_inject:{agent_name}",
                _INJECT_LOCK_TTL_SECONDS,
                client=self._redis_client(),
            )
        except Exception as e:  # noqa: BLE001 — redis down → proceed best-effort
            logger.warning(f"skill inject lock unavailable for {agent_name}: {e}")
            return None
        if lock.acquire():
            return lock
        raise SkillInjectionBusy(
            f"another skill injection is already running for {agent_name}"
        )

    def _release_inject_lock(self, lock, agent_name: str) -> None:
        """Ownership-checked compare-and-delete: only our own token releases.
        No-op for the ``None`` fail-open sentinel. ``agent_name`` is kept for
        the call-site signature; the lock already carries its own key."""
        if isinstance(lock, SingleFlightLock):
            lock.release_if_owned()

    # =========================================================================
    # In-container helpers (injected-python — zero shell interpolation of
    # library-derived names; the compatibility-collector idiom)
    # =========================================================================

    async def _run_agent_python(self, agent_name: str, script: str) -> Optional[Any]:
        """Run a python3 script inside the agent via base64 injection and parse
        its stdout as JSON. Returns None on any failure (callers fail open)."""
        from services.docker_service import execute_command_in_container

        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        # b64 charset is [A-Za-z0-9+/=] — shell-safe inside the double quotes.
        command = f'bash -c "echo {b64} | base64 -d | python3 - 2>/dev/null"'
        try:
            result = await execute_command_in_container(
                container_name=f"agent-{agent_name}",
                command=command,
                timeout=_EXEC_TIMEOUT,
            )
            raw = (result.get("output") or "").strip()
            if result.get("exit_code") != 0 or not raw:
                return None
            return json.loads(raw)
        except Exception as e:  # noqa: BLE001 — probes are advisory
            logger.warning(f"skill exec helper failed for {agent_name}: {e}")
            return None

    async def _read_agent_skill_metas(
        self, agent_name: str, skill_names: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Batch-read every .trinity-skill.json (+ dir existence) in ONE exec.

        Returns {name: {"exists": bool, "meta": dict|None}}; {} on failure
        (treated as no-meta → full inject, no prune — safe direction).
        """
        script = f"""
import json, os
names = {json.dumps(skill_names)}
out = {{}}
base = os.path.expanduser("~/.claude/skills")
for name in names:
    d = os.path.join(base, name)
    entry = {{"exists": os.path.isdir(d), "meta": None}}
    try:
        with open(os.path.join(d, {json.dumps(pkg.META_FILENAME)})) as fh:
            meta = json.load(fh)
        if isinstance(meta, dict):
            entry["meta"] = meta
    except Exception:
        pass
    out[name] = entry
print(json.dumps(out))
"""
        result = await self._run_agent_python(agent_name, script)
        return result if isinstance(result, dict) else {}

    async def _list_managed_skills(self, agent_name: str) -> Optional[List[str]]:
        """Names of skill dirs the PLATFORM manages, in ONE exec (ent#236).

        "Managed" == the directory carries a generated ``.trinity-skill.json``.
        That marker is the whole reconciliation model: it distinguishes a
        package this platform injected (and may therefore remove) from an
        agent-authored Playbook in the same directory (which it must never
        touch). Agent-authored skills have no meta and are invisible here.

        Returns None on ANY failure — the caller treats that as "unknown", and
        an unknown inventory must never be read as "nothing is assigned, remove
        everything". Names are re-validated backend-side before use: this list
        comes from the agent's own filesystem, i.e. untrusted input that later
        reaches path math.

        An ABSENT skills directory is an empty inventory (nothing is managed),
        and so is an entry or marker that is simply not there. Only an entry
        whose NAME could be a platform skill (`SKILL_NAME_RE`) is inspected at
        all; anything else (`.cache`, a stray symlink) can never be managed and
        is skipped unstat'ed, as it always was. Anything that could not be
        INSPECTED is a failure and the script prints ``null``: a directory that
        cannot be listed, or a candidate entry or marker whose stat fails (a
        skills dir that lists but cannot be searched, a child dir with no
        permissions). The script used to print ``[]`` for a failed listing, and
        `os.path.isdir`/`isfile` turn a failed stat into False, so an
        uninspectable inventory read as smaller than it is. A clean or
        reconciled pass ends the reconcile-refusal alarm (#3254, R10) and lets
        the gate reconcile drop unassigned defaults (`drop_after_prune`), so
        "could not look" must never read as "nothing there".
        """
        script = f"""
import json, os, re, stat
base = os.path.expanduser("~/.claude/skills")
meta_name = {json.dumps(pkg.META_FILENAME)}
skill_name = re.compile({json.dumps(pkg.SKILL_NAME_RE.pattern)})

def mode_of(path):
    # None: not there. Raises: could not look.
    try:
        return os.stat(path).st_mode
    except FileNotFoundError:
        return None

def inventory():
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        return []
    out = []
    for name in names:
        if not skill_name.match(name):
            continue
        d = os.path.join(base, name)
        mode = mode_of(d)
        if mode is None or not stat.S_ISDIR(mode):
            continue
        meta = mode_of(os.path.join(d, meta_name))
        if meta is not None and stat.S_ISREG(meta):
            out.append(name)
    return sorted(out)

try:
    print(json.dumps(inventory()))
except Exception:
    print("null")
"""
        result = await self._run_agent_python(agent_name, script)
        if not isinstance(result, list):
            return None
        return [n for n in result if isinstance(n, str) and pkg.validate_skill_name(n)]

    async def _probe_dependencies(
        self, agent_name: str, binaries: List[str], env_keys: List[str]
    ) -> Optional[Dict[str, Dict[str, bool]]]:
        """Declaration-only dep check (v1): binaries via shutil.which, env keys
        by NAME against process env ∪ .env key names (values never read).
        Names were regex-gated at contract extraction. None → probe unavailable.
        """
        if not binaries and not env_keys:
            return {"binaries": {}, "env": {}}
        script = f"""
import json, os, shutil
binaries = {json.dumps(sorted(set(binaries)))}
env_keys = {json.dumps(sorted(set(env_keys)))}
env_names = set(os.environ.keys())
try:
    with open(os.path.expanduser("~/.env")) as fh:
        for line in fh:
            key = line.split("=", 1)[0].strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            if key and not key.startswith("#"):
                env_names.add(key)
except Exception:
    pass
print(json.dumps({{
    "binaries": {{b: shutil.which(b) is not None for b in binaries}},
    "env": {{k: k in env_names for k in env_keys}},
}}))
"""
        result = await self._run_agent_python(agent_name, script)
        if not isinstance(result, dict):
            return None
        return result

    async def _finalize_injected_dirs(
        self,
        agent_name: str,
        skill_names: List[str],
        exec_paths: List[str],
        pruned_paths: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Post-restore finalization in ONE exec: chmod +x (git modes are
        dropped by restore's write_bytes), per-skill .gitignore lines,
        untracking already-committed matches, and reaping directories the prune
        just emptied (#1842).

        The gitignore step is load-bearing (strategy review F1): the 15-min git
        auto-sync deliberately COMMITS .claude/, so without per-name ignore
        lines every injected package lands in the agent's GitHub repo — the
        #1595/#1596 fleet bloat class. Only platform-injected names are
        ignored; agent-authored Playbooks keep committing.

        The empty-dir reap rides here rather than next to the per-file DELETEs
        because it needs to ASK the filesystem whether a directory is now empty
        — one in-agent exec answers that for every pruned path at once, where
        the remote file API would need a round trip per directory.
        """
        script = f"""
import json, os, stat, subprocess
names = {json.dumps(sorted(set(skill_names)))}
exec_paths = {json.dumps(sorted(set(exec_paths)))}
pruned_paths = {json.dumps(sorted(set(pruned_paths or [])))}
home = os.path.expanduser("~")
out = {{"chmod": 0, "gitignore": False, "untracked": False, "rmdir": 0, "errors": []}}
for rel in exec_paths:
    p = os.path.join(home, rel)
    try:
        os.chmod(p, stat.S_IMODE(os.stat(p).st_mode) | 0o111)
        out["chmod"] += 1
    except Exception:
        out["errors"].append("chmod:" + rel)
# #1842: compute_prune diffs MANIFESTS, and a manifest holds files, so dropping
# a package subdirectory deleted its files and left the directory standing. Climb
# from each pruned file toward the skill root, removing only what is already
# empty. `os.rmdir` IS the safety property: it refuses a directory holding
# anything, so runtime artifacts a skill's own scripts wrote (__pycache__,
# downloaded models) and agent-authored files keep the directory alive — the same
# "only remove what the platform wrote" guarantee compute_prune states. It also
# refuses a symlink (NotADirectoryError), so a doctored tree cannot redirect it.
for rel in pruned_paths:
    parts = rel.split("/")
    if len(parts) < 4 or parts[0] != ".claude" or parts[1] != "skills":
        continue  # prefix confinement, mirroring compute_prune's own guard
    if ".." in parts:
        # compute_prune already drops these, but the startswith() confinement
        # below is satisfied by `.claude/skills/x/../../..` — so without this the
        # LAST line of defense would be a prefix check that a traversal segment
        # walks straight through. Reject rather than rely on the caller.
        continue
    root = "/".join(parts[:3])
    d = os.path.dirname(rel)
    while d.startswith(root + "/"):
        try:
            os.rmdir(os.path.join(home, d))
            out["rmdir"] += 1
        except OSError:
            break  # non-empty, already gone, or not a directory — stop climbing
        d = os.path.dirname(d)
lines = [".claude/skills/%s/" % n for n in names]
gi = os.path.join(home, ".gitignore")
try:
    text = ""
    if os.path.exists(gi):
        with open(gi) as fh:
            text = fh.read()
    existing = set(text.splitlines())
    missing = [l for l in lines if l not in existing]
    if missing:
        with open(gi, "a") as fh:
            if text and not text.endswith("\\n"):
                fh.write("\\n")
            fh.write("\\n".join(missing) + "\\n")
    out["gitignore"] = True
except Exception:
    out["errors"].append("gitignore")
if os.path.isdir(os.path.join(home, ".git")) and names:
    try:
        proc = subprocess.run(
            ["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--"]
            + [".claude/skills/%s" % n for n in names],
            cwd=home, capture_output=True, timeout=20,
        )
        if proc.returncode == 0:
            out["untracked"] = True
        else:
            out["errors"].append("untrack")
    except Exception:
        out["errors"].append("untrack")
print(json.dumps(out))
"""
        return await self._run_agent_python(agent_name, script)

    async def _finalize_removed_dirs(
        self, agent_name: str, skill_names: List[str], deleted_paths: List[str]
    ) -> Optional[Dict[str, Any]]:
        """Post-removal finalization in ONE exec (ent#236): reap the directories
        the removal emptied, then drop the skills' `.gitignore` lines.

        The mirror of `_finalize_injected_dirs`, and it must undo BOTH of that
        method's durable side effects. Leaving the ignore line behind means the
        agent's `.gitignore` accumulates one dead line per skill ever injected,
        and — worse — a *re-created* agent-authored skill of the same name would
        stay silently ignored by the 15-min auto-sync, so the agent's own work
        would stop being committed. `git rm --cached` is deliberately NOT undone:
        the files are gone, so there is nothing to re-track.

        `os.rmdir` is again the safety property (#1842): it refuses a non-empty
        directory, so runtime artifacts and agent-authored files inside a removed
        skill's directory keep that directory alive rather than being swept with
        it — the "platform removes only what it wrote" guarantee, applied to
        directories.
        """
        script = f"""
import json, os
names = {json.dumps(sorted(set(skill_names)))}
deleted = {json.dumps(sorted(set(deleted_paths)))}
home = os.path.expanduser("~")
out = {{"rmdir": 0, "gitignore": False, "errors": []}}
roots = set()
for rel in deleted:
    parts = rel.split("/")
    if len(parts) < 4 or parts[0] != ".claude" or parts[1] != "skills":
        continue  # prefix confinement, mirroring compute_prune's own guard
    if ".." in parts:
        continue  # a traversal segment walks straight through a prefix check
    root = "/".join(parts[:3])
    roots.add(root)
    d = os.path.dirname(rel)
    while d.startswith(root + "/"):
        try:
            os.rmdir(os.path.join(home, d))
            out["rmdir"] += 1
        except OSError:
            break  # non-empty, already gone, or not a directory — stop climbing
        d = os.path.dirname(d)
# The skill root itself, which the climb above deliberately stops short of.
for root in sorted(roots):
    try:
        os.rmdir(os.path.join(home, root))
        out["rmdir"] += 1
    except OSError:
        pass
gi = os.path.join(home, ".gitignore")
drop = set(".claude/skills/%s/" % n for n in names)
try:
    if os.path.exists(gi):
        with open(gi) as fh:
            lines = fh.read().splitlines()
        kept = [l for l in lines if l not in drop]
        if len(kept) != len(lines):
            with open(gi, "w") as fh:
                fh.write("\\n".join(kept) + ("\\n" if kept else ""))
    out["gitignore"] = True
except Exception:
    out["errors"].append("gitignore")
print(json.dumps(out))
"""
        return await self._run_agent_python(agent_name, script)

    # =========================================================================
    # Skill Injection (ent#183 — full directory packages)
    # =========================================================================

    async def inject_skills(
        self,
        agent_name: str,
        skill_names: Optional[List[str]] = None,
        force: bool = True,
        *,
        assigned_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Inject skills into a running agent as full directory packages.

        Args:
            agent_name: Name of the agent
            skill_names: Skill names to inject, or None to use assigned skills
            force: False (agent start) skips skills whose agent-side version
                   matches the library tree SHA; True (manual sync / REST)
                   re-injects unconditionally as a repair action.
            assigned_only: #2703 — re-read the assignment rows INSIDE the lock
                   and skip any name no longer assigned. The delivery path sets
                   it (its list was read before the lock; a concurrent unassign
                   would otherwise land a package with no row). Other callers
                   keep their explicit list verbatim.

        Returns:
            Dict with per-skill results:
            {success, skills_injected, skills_unchanged, skills_failed,
             skills_conflict, conflicts: [name],
             results: {name: {success, status, files_written, error?, warnings}}}
            status ∈ injected | unchanged | fallback | failed | conflict —
            `conflict` (#2914) is a same-named agent-authored directory the
            platform refused to write into; it is neither injected nor failed.

        Raises:
            SkillInjectionBusy: another injection holds the per-agent lock.
        """
        if skill_names is None:
            skill_names = db.get_agent_skill_names(agent_name)

        if not skill_names:
            return {
                "success": True,
                "message": "No skills to inject",
                "skills_injected": 0,
                "skills_unchanged": 0,
                "skills_failed": 0,
                "results": {},
            }

        lock_token = self._acquire_inject_lock(agent_name)
        try:
            return await self._inject_skills_locked(
                agent_name, skill_names, force, assigned_only=assigned_only
            )
        finally:
            self._release_inject_lock(lock_token, agent_name)

    async def _inject_skills_locked(
        self, agent_name: str, skill_names: List[str], force: bool,
        *, assigned_only: bool = False,
    ) -> Dict[str, Any]:
        client = get_agent_client(agent_name)
        results: Dict[str, Dict[str, Any]] = {}
        # ent#237: resolve ONCE for the whole injection. Re-resolving per skill
        # would let a concurrent admin sync move a source mid-loop and inject a
        # half-and-half set; one snapshot means every skill in this run comes
        # from the precedence state that was in force when it started.
        resolution = await asyncio.to_thread(self._resolution)
        tree_shas: Dict[str, Dict[str, str]] = {}
        source_commits: Dict[str, Optional[str]] = {}
        for entry in resolution.values():
            clone = entry["clone"]
            if clone.source_id not in tree_shas:
                tree_shas[clone.source_id] = await asyncio.to_thread(clone.tree_shas)
                source_commits[clone.source_id] = await asyncio.to_thread(
                    clone.current_commit
                )
        # The bulk-assign PUT historically persisted arbitrary strings, so the
        # ONE name guard must run before any name reaches an in-container exec.
        valid_names = [n for n in skill_names if pkg.validate_skill_name(n)]
        # ent#530 AC3: which assigned sets name each skill, recorded in the
        # injected meta and the CLAUDE.md section so the agent can say why a
        # skill is present. Cosmetic — never fails an injection.
        via_sets = await asyncio.to_thread(_via_sets_or_empty, agent_name)
        # #2703: re-read assignments INSIDE the lock — the mirror of
        # `_remove_skills_locked`'s `still_assigned` guard. A PUT on worker A
        # computes its list, commits, and starts injecting; a DELETE on worker B
        # commits and hits SkillInjectionBusy → deferred. Without this, A lands
        # the package with no row behind it, until the next start's reconcile.
        # An unreadable table trusts the caller's list (fail-open, like removal).
        assigned_now = None
        if assigned_only:
            try:
                assigned_now = set(db.get_agent_skill_names(agent_name))
            except Exception:  # noqa: BLE001
                assigned_now = None
        if assigned_now is not None:
            for gone in [n for n in valid_names if n not in assigned_now]:
                results[gone] = {
                    "success": True, "status": "unassigned_meanwhile",
                    "files_written": 0, "warnings": [],
                }
            valid_names = [n for n in valid_names if n in assigned_now]
        agent_metas = await self._read_agent_skill_metas(agent_name, valid_names)

        total_cap = pkg.skills_total_max_bytes()
        per_skill_cap = pkg.skill_max_bytes()
        running_total = 0
        exec_paths: List[str] = []
        injected_names: List[str] = []
        # #1842: paths the prune deleted, so finalize can reap any directory
        # they leave empty.
        pruned_paths: List[str] = []
        contracts: Dict[str, Dict[str, Any]] = {}

        for skill_name in skill_names:
            warnings: List[str] = []

            if skill_name in results:      # #2703: decided under the lock above
                continue
            if not pkg.validate_skill_name(skill_name):
                results[skill_name] = {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": "invalid_skill_name", "warnings": [],
                }
                continue

            # Direct parse, not get_skill(): the batch tree_shas above already
            # covers versions — get_skill would fork one git subprocess per
            # skill per injection. Path still derives from the one sanitized
            # chokepoint, now the owning source's (ent#237).
            entry = resolution.get(skill_name)
            skill_dir = None if entry is None else entry["clone"].skill_dir(skill_name)
            skill_file = None if skill_dir is None else skill_dir / "SKILL.md"
            if entry is None or skill_file is None or not skill_file.exists():
                results[skill_name] = {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": "Skill not found in library", "warnings": [],
                }
                continue
            clone = entry["clone"]
            skill = self._parse_skill_info(clone, skill_name, skill_file)
            contracts[skill_name] = skill
            warnings.extend(skill.get("contract_warnings") or [])

            # A shadowed assignment is honoured (the winner is injected) but the
            # operator is told, so "I assigned Community's copy and got Acme's"
            # is never silent — the AC#4 rule applied at inject time, not just
            # in the listing.
            if entry["shadowed_by"]:
                warnings.append(f"shadowed_source:{entry['source_name']}")

            # #672: a deprecated skill is still injected — retiring it is the
            # library's call, not a reason to break an agent that holds it —
            # and every outcome below says so. Informational: never a failure.
            deprecation = pkg.deprecation_warning(skill)
            if deprecation:
                warnings.append(deprecation)

            tree_sha = tree_shas.get(clone.source_id, {}).get(skill_name)
            agent_entry = agent_metas.get(skill_name) or {}
            agent_meta = agent_entry.get("meta") if isinstance(agent_entry, dict) else None

            # #2914: a directory the platform did not write is the agent's own
            # playbook under the same bare name, NOT an older copy of this
            # skill — the library and the agent's repo share one flat namespace
            # on the agent side, so a name match proves nothing. Refuse before
            # a single byte is staged: no archive, no restore, no `.gitignore`
            # line, no untracking, and the name is left out of the CLAUDE.md
            # Platform Skills section because the agent's copy is what runs.
            # `force` does not override this — a manual Sync is a repair of
            # platform-written packages, never permission to replace agent
            # work. The verdict is recorded on the assignment row below so the
            # Skills tab shows it to an operator who never sees this response.
            # A platform-managed directory (meta present) keeps upgrading in
            # place, and an unreadable probe (`agent_metas == {}`) keeps the
            # pre-existing fail-open direction rather than refusing the whole
            # start path on a transient exec fault.
            if agent_entry.get("exists") and not isinstance(agent_meta, dict):
                results[skill_name] = {
                    "success": False, "status": "conflict", "files_written": 0,
                    "error": (
                        "name_conflict: the agent already has its own "
                        f".claude/skills/{skill_name}/ (not platform-managed); "
                        "left untouched"
                    ),
                    "warnings": warnings,
                }
                continue

            if (
                not force
                and tree_sha
                and isinstance(agent_meta, dict)
                and agent_meta.get("version") == tree_sha
            ):
                results[skill_name] = {
                    "success": True, "status": "unchanged",
                    "files_written": 0, "warnings": warnings,
                }
                continue

            archive = await asyncio.to_thread(clone.archive_skill, skill_name)
            if archive:
                # ent#332: strip the OWNING source's layout prefix and rewrite
                # arcnames to the canonical agent-side destination.
                members, filter_warnings, total = pkg.filter_skill_archive(
                    archive, skill_name, source_root=clone.skills_rel_root()
                )
            else:
                members, filter_warnings, total = [], [], 0
            warnings.extend(filter_warnings)

            if not members:
                results[skill_name] = {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": "skill package empty (no committed regular files)",
                    "warnings": warnings,
                }
                continue

            if total > per_skill_cap:
                results[skill_name] = {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": f"skill_too_large: {total} bytes exceeds cap {per_skill_cap}",
                    "warnings": warnings,
                }
                continue
            if running_total + total > total_cap:
                results[skill_name] = {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": f"skills_total_cap_exceeded: cap {total_cap} bytes",
                    "warnings": warnings,
                }
                continue
            running_total += total

            manifest = [arcname for arcname, _c, _m in members]
            meta = {
                "version": tree_sha,
                # ent#237: the OWNING source's commit, not a library-wide one —
                # with several sources there is no single library commit, and
                # stamping the wrong source's SHA would make the agent-side
                # version record unauditable.
                "commit": source_commits.get(clone.source_id),
                "source_id": clone.source_id,
                "manifest": manifest,
                "injected_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            if via_sets.get(skill_name):
                meta["via_sets"] = sorted(via_sets[skill_name])
            tar_bytes = await asyncio.to_thread(
                pkg.build_injection_tar, skill_name, members, meta
            )

            outcome = await self._restore_skill(
                agent_name, client, skill_name, tar_bytes, members, warnings, meta
            )
            if outcome["status"] in ("injected", "fallback"):
                injected_names.append(skill_name)
                if outcome["status"] == "injected":
                    # fallback wrote ONLY SKILL.md — queuing its executables
                    # would chmod nonexistent files and stamp spurious
                    # finalize_partial warnings on every old-image start.
                    exec_paths.extend(pkg.executable_paths(members))
                    # Prune only what a PREVIOUS injection wrote (manifest diff)
                    # — never runtime artifacts or agent-authored files. An
                    # unmanaged dir never reaches here (#2914 refusal above).
                    prev = (agent_meta or {}).get("manifest")
                    stale, truncated = pkg.compute_prune(prev, manifest, skill_name)
                    if truncated:
                        warnings.append("prune_truncated")
                    for path in stale:
                        deleted = await self._delete_agent_file(client, path)
                        if deleted:
                            pruned_paths.append(path)
                        else:
                            warnings.append(f"stale_delete_failed:{path}")
            results[skill_name] = outcome

        # Post-restore finalization: chmod + gitignore + untrack, one exec.
        if injected_names:
            finalize = await self._finalize_injected_dirs(
                agent_name, injected_names, exec_paths, pruned_paths
            )
            if not isinstance(finalize, dict):
                for name in injected_names:
                    results[name]["warnings"].append("gitignore_update_failed")
            elif finalize.get("errors"):
                for name in injected_names:
                    results[name]["warnings"].append(
                        "finalize_partial:" + ",".join(finalize["errors"])[:120]
                    )

        # Declaration-only dep check — runs for unchanged skills too, so
        # CLAUDE.md annotations stay fresh when the environment changes.
        await self._apply_dep_warnings(agent_name, contracts, results)

        success_statuses = {"injected", "fallback", "unchanged"}
        success_count = sum(
            1 for r in results.values() if r["status"] in ("injected", "fallback")
        )
        unchanged_count = sum(1 for r in results.values() if r["status"] == "unchanged")
        error_count = sum(1 for r in results.values() if r["status"] == "failed")
        conflict_names = sorted(n for n, r in results.items() if r["status"] == "conflict")

        # CLAUDE.md lists ALL assigned skills present on the agent — a
        # 1-of-19-changed start must not shrink the section to this pass's
        # writes (eng review #5).
        present = [n for n, r in results.items() if r["status"] in success_statuses]
        if present:
            await self._update_claude_md_skills_section(client, present, results, via_sets)

        # #2914: the durable verdict. Stamp conflicts, clear the stamp on names
        # that landed; a failed restore keeps whatever the row had (not a
        # resolution). Best-effort — a row write must never fail an injection.
        self._record_delivery_status(agent_name, conflict_names, present)

        return {
            # A conflict is not an injection error: the platform did exactly
            # what it should (nothing), and counting it as failure would raise
            # a fleet-reinject alarm on every auto-sync for as long as the
            # operator leaves the two same-named skills side by side.
            "success": error_count == 0,
            "skills_injected": success_count,
            "skills_unchanged": unchanged_count,
            "skills_failed": error_count,
            "skills_conflict": len(conflict_names),
            "conflicts": conflict_names,
            "results": results,
        }

    @staticmethod
    def _record_delivery_status(
        agent_name: str, conflicted: List[str], resolved: List[str]
    ) -> None:
        if not conflicted and not resolved:
            return
        try:
            db.set_skill_delivery_status(agent_name, conflicted, resolved)
        except Exception as e:  # noqa: BLE001 — the row is a mirror, not the source
            logger.warning(f"skill delivery_status write failed for {agent_name}: {e}")

    # =========================================================================
    # Delivery on assign (#2703)
    # =========================================================================

    async def deliver_assigned(
        self, agent_name: str, requested: List[str]
    ) -> Dict[str, Any]:
        """`_deliver_assigned`, plus the deprecation notice for the names in it (#672).

        The delivery report reduces each skill to a status, and several of its
        outcomes never run an injection (`pending_start`, `docker_unavailable`)
        or answer before one finishes (`in_progress`) — so an injection warning
        cannot be what tells the caller a skill it just assigned is deprecated.
        The notice comes from the library entry instead
        and is stamped on whatever report delivery produced: the code
        `deprecated[:<successor>]` goes FIRST in `skills[name]["warnings"]`,
        once, ahead of any codes the injection itself reported for that skill
        (#3136 — a missing dependency must survive the stamp).

        The library read (git I/O) runs BESIDE delivery, started first, so it
        never delays delivery. A slow delivery (the budget-bound `in_progress`
        path) finds it long finished; a fast outcome (`pending_start`,
        `docker_unavailable`) waits for it before answering — normally a cached
        listing read.
        """
        notes_task = asyncio.ensure_future(
            asyncio.to_thread(self._deprecation_notes, requested)
        )
        report = await self._deliver_assigned(agent_name, requested)
        notes = await notes_task
        skills = report.get("skills")
        if notes and isinstance(skills, dict):
            for name, code in notes.items():
                if isinstance(skills.get(name), dict):
                    rest = [w for w in skills[name].get("warnings") or []
                            if not pkg.is_deprecation_code(w)]
                    skills[name]["warnings"] = [code, *rest]
        return report

    def _deprecation_notes(self, names: List[str]) -> Dict[str, str]:
        """`{name: warning code}` for the deprecated names among `names`.

        Best-effort by contract: the assignment row is already committed, so an
        unreadable library costs the caller the notice, never the write.
        """
        wanted = set(names)
        try:
            return {
                skill["name"]: code
                for skill in self.list_skills()
                if skill["name"] in wanted
                and (code := pkg.deprecation_warning(skill))
            }
        except Exception as e:  # noqa: BLE001 — never fail a committed assign
            logger.warning(f"deprecation lookup failed; delivery report left unannotated: {e}")
            return {}

    async def _deliver_assigned(
        self, agent_name: str, requested: List[str]
    ) -> Dict[str, Any]:
        """Deliver just-assigned skills to the agent and say honestly what happened.

        The counterpart of `remove_skills` on the write side — before this,
        assigning wrote a row and stopped, and the skill reached the agent only
        on a manual Sync or the next start, while unassigning already removed
        the package (ent#236). Same contract as removal: the row is committed and
        authoritative, delivery is best-effort, and NOTHING here fails the
        caller's write.

        Runs the START-PATH injection (every assigned name, `force=False`), not a
        subset: `_inject_skills_locked` rewrites CLAUDE.md's Platform Skills
        section to the names of the run it is in, so a subset call on an agent
        holding ten skills would leave it advertising one. A just-assigned skill
        has no agent-side meta and is injected; unchanged siblings cost one
        batched metas read. The report is projected onto `requested`.

        Returns `{status, reason?, conflicts?, skills: {name: {status, error?, warnings?}}}`
        where status is `injected` | `partial` | `conflict` | `pending_start` |
        `in_progress` | `not_delivered`:
          conflict        (#2914) every requested name collides with an
                          agent-authored skill dir; nothing was written and the
                          rows carry `delivery_status='conflict'`. A mixed
                          outcome is `partial` with `conflicts` listing them
          pending_start   the container is stopped; the start path delivers
          in_progress     the injection outlived SKILL_DELIVERY_BUDGET_SECONDS and
                          continues in the background (WS trigger on completion)
          not_delivered   + reason: docker_unavailable | injection_in_progress |
                          agent_not_ready | injection_error

        `warnings` (#3136) is present only on a skill this injection put on the
        agent (`injected` / `fallback` / `unchanged`) that reported any, and
        holds the same public codes the start endpoint returns
        (`pkg.public_warnings`): `missing_binary:<b>`, `missing_env:<KEY>`,
        `packages_not_checked`, … — codes, never a path or a label. Absent
        otherwise, so a clean skill's entry is exactly `{"status": "injected"}`.
        """
        names = sorted({n for n in requested if pkg.validate_skill_name(n)})
        if not names:
            return {"status": "injected", "skills": {}}

        from services import docker_utils
        try:
            state = await docker_utils.agent_container_state_async(agent_name)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"skill delivery: container state unreadable for {agent_name}: {e}")
            state = None
        if state is None:
            # Docker could not be asked — NOT "stopped". Guessing pending_start
            # here would promise a start-path delivery that may never come.
            return self._delivery_report(names, "not_delivered", reason="docker_unavailable")
        if state != "running":
            return self._delivery_report(names, "pending_start")

        task = asyncio.create_task(self._deliver_with_busy_retry(agent_name))
        done, _ = await asyncio.wait({task}, timeout=SKILL_DELIVERY_BUDGET_SECONDS)
        if not done:
            # Keep the work; give the caller an honest answer now. The WS
            # trigger fires when it lands so open surfaces still converge.
            _BACKGROUND_DELIVERIES.add(task)
            task.add_done_callback(_BACKGROUND_DELIVERIES.discard)
            task.add_done_callback(
                lambda t, a=agent_name: self._finish_background_delivery(t, a)
            )
            return self._delivery_report(names, "in_progress")

        try:
            result = task.result()
        except SkillInjectionBusy:
            return self._delivery_report(names, "not_delivered", reason="injection_in_progress")
        except Exception as e:  # noqa: BLE001 — never fail a committed assign
            reason = "agent_not_ready" if self._looks_unreachable(e) else "injection_error"
            logger.warning(f"skill delivery failed for {agent_name}: {e}")
            return self._delivery_report(names, "not_delivered", reason=reason)

        per = {}
        for n in names:
            r = (result.get("results") or {}).get(n) or {}
            st = r.get("status")
            if st in ("injected", "fallback", "unchanged"):
                per[n] = {"status": "injected"}
                warnings = pkg.public_warnings(r.get("warnings"))
                if warnings:
                    per[n]["warnings"] = warnings
            elif st == "unassigned_meanwhile":
                per[n] = {"status": "unassigned_meanwhile"}
            elif st == "conflict":
                # #2914: named, not folded into `failed` — the next action is
                # different (unassign, or rename the agent's own skill), and
                # a retry via Sync would refuse again by design.
                per[n] = {"status": "conflict", "error": str(r.get("error") or "name_conflict")}
            else:
                err = str(r.get("error") or "injection_error")
                per[n] = {
                    "status": "failed",
                    "error": "agent_not_ready" if self._looks_unreachable(err) else err,
                }
        delivered = sum(1 for v in per.values() if v["status"] == "injected")
        conflicts = sorted(n for n, v in per.items() if v["status"] == "conflict")
        failed = [n for n, v in per.items() if v["status"] == "failed"]
        if delivered == len(per):
            status = "injected"
        elif delivered:
            status = "partial"
        elif conflicts and not failed:
            status = "conflict"
        else:
            status = "not_delivered"
        report = {"status": status, "skills": per}
        if conflicts:
            report["conflicts"] = conflicts
        if status == "not_delivered":
            errs = {v.get("error") for v in per.values() if v["status"] == "failed"}
            report["reason"] = "agent_not_ready" if errs == {"agent_not_ready"} else "injection_error"
        await self._audit_delivery(agent_name, names, report)
        return report

    @staticmethod
    def _finish_background_delivery(task: "asyncio.Task", agent_name: str) -> None:
        """Done-callback for a delivery that outlived the request budget.
        Retrieves the outcome (an un-retrieved task exception is only ever
        logged at GC, as "Task exception was never retrieved", far from the
        cause) and fires the WS trigger either way — a failed late delivery
        still changed nothing the listing shows, and a refetch is harmless."""
        try:
            result = task.result()
            logger.info(
                f"skill delivery for {agent_name} finished in the background: "
                f"{result.get('skills_injected', 0)} injected, "
                f"{result.get('skills_failed', 0)} failed"
            )
        except asyncio.CancelledError:
            return
        except Exception as e:  # noqa: BLE001
            logger.warning(f"background skill delivery failed for {agent_name}: {e}")
        asyncio.ensure_future(broadcast_skills_changed(agent_name))

    async def _deliver_with_busy_retry(self, agent_name: str) -> Dict[str, Any]:
        try:
            return await self.inject_skills(agent_name, None, force=False, assigned_only=True)
        except SkillInjectionBusy:
            await asyncio.sleep(_DELIVERY_BUSY_RETRY_SECONDS)
            return await self.inject_skills(agent_name, None, force=False, assigned_only=True)

    @staticmethod
    def _delivery_report(names: List[str], status: str, reason: Optional[str] = None) -> Dict[str, Any]:
        report: Dict[str, Any] = {"status": status, "skills": {n: {"status": status} for n in names}}
        if reason:
            report["reason"] = reason
        return report

    @staticmethod
    def _looks_unreachable(err: Any) -> bool:
        """A `running` container whose agent-server is not up yet (startup.sh
        still cloning) answers connection-refused; that is `agent_not_ready`,
        not an injection defect."""
        text = str(err).lower()
        return any(k in text for k in ("connect", "refused", "unreachable", "timed out", "timeout"))

    async def _audit_delivery(self, agent_name: str, names: List[str], report: Dict[str, Any]) -> None:
        """Mirror of `_audit_removal`: counts and names only. Never raises."""
        try:
            from services.platform_audit_service import platform_audit_service, AuditEventType
            await platform_audit_service.log(
                event_type=AuditEventType.CONFIGURATION,
                event_action="skill_delivered",
                source="api",
                target_type="agent",
                target_id=agent_name,
                details={
                    "trigger": "assign",
                    "status": report.get("status"),
                    "reason": report.get("reason"),
                    "skills": names[:50],
                },
            )
        except Exception:  # noqa: BLE001
            pass

    # =========================================================================
    # Skill Removal + start-path reconciliation (ent#236)
    # =========================================================================

    async def remove_skills(
        self, agent_name: str, skill_names: List[str]
    ) -> Dict[str, Any]:
        """Remove injected skill packages from a running agent (ent#236).

        The counterpart of :meth:`inject_skills`, and the reason unassigning
        finally means something: before this, an unassigned skill stayed on the
        agent forever.

        Removal deletes ONLY what a previous injection wrote — the paths in that
        skill's own `.trinity-skill.json` manifest — so agent-authored files and
        runtime artifacts inside the directory survive. A directory with no meta
        was never injected by the platform and is left completely alone.

        Takes the SAME per-agent lock as injection: both mutate
        `~/.claude/skills/` and both read-modify-write CLAUDE.md, so they must
        never interleave.

        Raises:
            SkillInjectionBusy: another injection/removal holds the lock.
        """
        names = sorted({n for n in skill_names if pkg.validate_skill_name(n)})
        if not names:
            return {
                "success": True, "skills_removed": 0, "skills_failed": 0, "results": {},
            }

        lock_token = self._acquire_inject_lock(agent_name)
        try:
            return await self._remove_skills_locked(agent_name, names)
        finally:
            self._release_inject_lock(lock_token, agent_name)

    async def _remove_skills_locked(
        self, agent_name: str, names: List[str]
    ) -> Dict[str, Any]:
        # Re-read assignments INSIDE the lock and refuse to remove anything
        # still assigned (#1445's check-then-write pattern). The bulk PUT
        # computes `previous - new` before it takes this lock, so two concurrent
        # PUTs can each hand us a name the other just re-assigned — without this
        # the agent silently loses a skill it is supposed to have until its next
        # start. It also makes the API safe against a caller that simply asks
        # for the wrong thing: an assigned skill is never removable.
        try:
            still_assigned = set(db.get_agent_skill_names(agent_name))
        except Exception:  # noqa: BLE001 — unreadable ⇒ trust the caller's list
            still_assigned = set()

        results: Dict[str, Dict[str, Any]] = {}
        skipped = [n for n in names if n in still_assigned]
        for name in skipped:
            results[name] = {
                "success": True, "status": "still_assigned",
                "files_deleted": 0, "warnings": ["removal_skipped:still_assigned"],
            }
        names = [n for n in names if n not in still_assigned]
        if not names:
            return {
                "success": True, "skills_removed": 0, "skills_failed": 0,
                "results": results,
            }

        client = get_agent_client(agent_name)
        metas = await self._read_agent_skill_metas(agent_name, names)

        if not metas:
            # The batch meta read returns {} on ANY exec failure, and the script
            # always emits one entry per requested name — so an empty dict means
            # "could not look", never "nothing is there". Reporting `not_present`
            # here would claim a removal that never happened; defer instead and
            # let the start-path reconcile finish the job.
            results.update({
                n: {
                    "success": False, "status": "deferred", "files_deleted": 0,
                    "warnings": ["removal_deferred:probe_unavailable"],
                }
                for n in names
            })
            return {
                "success": False,
                "skills_removed": 0,
                "skills_failed": len(names),
                "results": results,
            }

        deleted_paths: List[str] = []
        touched_names: List[str] = []
        # Only fully-removed skills get their `.gitignore` line stripped — see
        # the finalize call below.
        cleared_names: List[str] = []

        for name in names:
            entry = metas.get(name) or {}
            meta = entry.get("meta") if isinstance(entry, dict) else None

            if not entry.get("exists"):
                results[name] = {
                    "success": True, "status": "not_present",
                    "files_deleted": 0, "warnings": [],
                }
                continue

            if not isinstance(meta, dict):
                # No meta ⇒ the platform never wrote this directory (an
                # agent-authored Playbook of the same name, or the pre-#183
                # single-file era). Injection refuses the same directory with
                # a `conflict` verdict (#2914); neither side ever touches it.
                results[name] = {
                    "success": True, "status": "not_managed",
                    "files_deleted": 0, "warnings": ["unmanaged_dir_kept"],
                }
                continue

            paths, truncated = pkg.compute_removal(meta.get("manifest"), name)
            warnings: List[str] = ["removal_truncated"] if truncated else []
            meta_path = f".claude/skills/{name}/{pkg.META_FILENAME}"
            deleted = 0
            failed = 0
            for path in paths:
                # compute_removal puts the meta LAST precisely so this check is
                # possible: if any file delete failed, keeping the meta keeps the
                # package platform-managed and retryable. Dropping it here would
                # leave the survivors as unmanaged orphans no prune could reach —
                # the same reasoning that keeps it on truncation.
                if path == meta_path and failed:
                    warnings.append("removal_incomplete_meta_kept")
                    continue
                if await self._delete_agent_file(client, path):
                    deleted += 1
                    deleted_paths.append(path)
                else:
                    failed += 1
                    warnings.append(f"stale_delete_failed:{path}")

            touched_names.append(name)
            if failed == 0 and not truncated:
                cleared_names.append(name)
            results[name] = {
                "success": failed == 0,
                "status": "removed" if failed == 0 else "partial",
                "files_deleted": deleted,
                "warnings": warnings,
            }

        if deleted_paths or cleared_names:
            # The `.gitignore` line is stripped ONLY for skills whose package is
            # provably gone. Stripping it while injected files survive would let
            # the 15-min git auto-sync commit them into the agent's repo — the
            # #1595/#1596 bloat class the ignore line exists to prevent.
            finalize = await self._finalize_removed_dirs(
                agent_name, cleared_names, deleted_paths
            )
            if not isinstance(finalize, dict) or finalize.get("errors"):
                for name in cleared_names:
                    results[name]["warnings"].append("gitignore_cleanup_failed")

        # Rebuild the CLAUDE.md section from what's still assigned AND present.
        # Missing-dep annotations are not recomputed here (no injection ran, so
        # there is no fresh probe) — they come back on the next inject/start.
        if touched_names:
            await self._rebuild_claude_md_after_removal(agent_name, client, set(names))

        removed_count = sum(1 for r in results.values() if r["status"] == "removed")
        failed_count = sum(
            1 for r in results.values() if r["status"] in ("partial", "deferred")
        )
        return {
            "success": failed_count == 0,
            "skills_removed": removed_count,
            "skills_failed": failed_count,
            "results": results,
        }

    async def _rebuild_claude_md_after_removal(
        self, agent_name: str, client, just_removed: set
    ) -> None:
        """Re-render the Platform Skills section without the removed skills."""
        try:
            remaining = [
                n for n in db.get_agent_skill_names(agent_name)
                if n not in just_removed and pkg.validate_skill_name(n)
            ]
            present: List[str] = []
            if remaining:
                metas = await self._read_agent_skill_metas(agent_name, remaining)
                # An unreadable inventory must not shrink the section to nothing;
                # keep every still-assigned skill listed in that case.
                present = (
                    [n for n in remaining if (metas.get(n) or {}).get("exists")]
                    if metas else remaining
                )
            await self._update_claude_md_skills_section(
                client, present, via_sets=await asyncio.to_thread(_via_sets_or_empty, agent_name))
        except Exception as e:  # noqa: BLE001 — cosmetic, never fails a removal
            logger.warning(f"CLAUDE.md rebuild after removal failed for {agent_name}: {e}")

    async def reconcile_agent_skills(
        self, agent_name: str, assigned_names: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Remove platform-managed skills the agent is no longer assigned (ent#236).

        This is how a removal reaches an agent that was STOPPED when the
        unassign happened. The assignment row is already gone by then, so there
        is nothing to replay — the agent's own filesystem is diffed against the
        current assignment set instead. Reconciliation (not a tombstone table)
        also means every removal route converges here: single DELETE, bulk-PUT
        shrink, even a direct DB edit.

        Runs on the start path AFTER injection, and deliberately also when ZERO
        skills are assigned — that is exactly the "unassigned the last skill"
        case, which an early return would strand forever.

        Never raises: reconciliation is best-effort cleanup and must not be able
        to fail an agent start.
        """
        from utils.helpers import utc_now_iso

        started_at = utc_now_iso()   # the refusal clear's evidence floor (#3254)
        try:
            if assigned_names is None:
                assigned_names = db.get_agent_skill_names(agent_name)
            assigned = {n for n in assigned_names if pkg.validate_skill_name(n)}

            managed = await self._list_managed_skills(agent_name)
            if managed is None:
                # Not silent (#3254 fresh review): an inventory that cannot be
                # taken (one skill-named entry that cannot be listed or stat'ed,
                # or a failed probe) blocks every pass on this agent — no prune,
                # no gate drop, no refusal clear — until it can be taken again.
                logger.warning(
                    f"skill reconcile skipped for {agent_name}: its skills inventory "
                    f"could not be inspected; nothing is pruned and an open refusal "
                    f"alarm stays")
                return {"status": "skipped", "reason": "inventory_unavailable"}

            orphans = sorted(set(managed) - assigned)
            if not orphans:
                self._clear_reconcile_refusal(agent_name, started_at)
                return {"status": "clean", "removed": 0}

            cap = _reconcile_max_removals()
            if len(orphans) > cap:
                # Blast-radius refusal (#1638/#1644 discipline). A wiped or
                # reset `agent_skills` table looks EXACTLY like a legitimate
                # mass-unassign from here, and one of those two readings deletes
                # every skill on every agent in the fleet on the next restart.
                # Keeping files is the recoverable direction; the operator can
                # unassign in smaller batches or raise the cap deliberately.
                self._announce_reconcile_refusal(agent_name, len(orphans), cap)
                return {
                    "status": "refused", "removed": 0,
                    "orphans": len(orphans), "cap": cap,
                }

            result = await self.remove_skills(agent_name, orphans)
            await self._audit_removal(
                agent_name, orphans, result, trigger="reconcile"
            )
            self._clear_reconcile_refusal(agent_name, started_at)
            return {
                "status": "reconciled",
                "removed": result.get("skills_removed", 0),
                "failed": result.get("skills_failed", 0),
                "skills": orphans,
                "results": result.get("results", {}),
            }
        except SkillInjectionBusy:
            return {"status": "skipped", "reason": "injection_already_running"}
        except Exception as e:  # noqa: BLE001 — never fail an agent start
            logger.warning(f"skill reconcile failed for {agent_name}: {e}")
            return {"status": "skipped", "reason": "error"}

    def _announce_reconcile_refusal(
        self, agent_name: str, orphan_count: int, cap: int
    ) -> None:
        """ERROR + operator alarm for a refused reconcile. Never raises.

        Carries COUNTS ONLY — never the skill names. The alarm lands in durable,
        operator-visible state, and G-04's lesson is that the "show them what
        would be deleted" instinct is how that state starts carrying content it
        shouldn't. The names are already available via the skills API.

        #3254: one platform condition per refused agent,
        `skills_reconcile_refused:<agent>` on the `_skills-sync` host. A repeat
        refusal (each start of that agent, whatever its orphan count) updates
        the one pending row in place — latest count, seen count, last-seen
        time — where the old `skills-reconcile-{agent}-{count}` id filed a new
        row whenever the count moved. The clear is `_clear_reconcile_refusal`.
        The kind's 30-day net lifetime is the fallback for a clear lost to a
        crash, and it also ends a refusal that nothing re-reads: the refusal is
        read again only when that agent next starts, so one left running past
        30 days with the refusal standing leaves the queue (accepted in the
        #3254 plan). `observe` never raises and logs its own failure, and
        nothing here retries: the next start re-reads it.
        """
        from services import platform_alerts

        message = (
            f"[Skills] REFUSED reconcile for agent '{agent_name}': {orphan_count} "
            f"orphaned skill package(s) exceeds the per-agent cap of {cap}. Nothing "
            f"was removed. Verify the agent's assignments are intact, then unassign "
            f"in smaller batches or raise SKILLS_RECONCILE_MAX_REMOVALS (ent#236)."
        )
        logger.error(message)
        platform_alerts.observe(
            RECONCILE_ALARM_AGENT_NAME, "skills_reconcile_refused", agent_name,
            priority="high",
            title=f"Skill reconcile refused: {agent_name}",
            question=message,
            context={
                "alert_type": "skills_reconcile_blast_radius",
                "agent_name": agent_name,
                "orphan_count": orphan_count,
                "cap": cap,
            },
        )

    def _clear_reconcile_refusal(self, agent_name: str, pass_started_at: str) -> None:
        """The agent's orphan set is back under the cap — a "clean" or
        "reconciled" pass — so the refusal no longer holds and the platform
        ends its row (#3254). Only those two outcomes call this: a skipped pass
        (unreadable inventory, a busy lock, an error) looked at nothing and is
        not evidence of recovery (R10). A refusal read after this pass started
        is newer than its evidence and stays (`skills_alarm_last_read_before`).
        On an install that never raised the alarm this is one read and no
        write. Never raises."""
        from services import platform_alerts
        if skills_alarm_last_read_before("skills_reconcile_refused", agent_name, pass_started_at):
            platform_alerts.clear(RECONCILE_ALARM_AGENT_NAME, "skills_reconcile_refused",
                                  agent_name)

    def _record_adoption_failure(
        self, url: str, message: str, *, steady_state: bool = False
    ) -> None:
        """Log + operator alarm for a refused/failed legacy adoption (ent#346).

        Never raises — adoption is fail-soft and must not block a sync of
        already-migrated sources.

        The AC asks for this because the old code answered every failure with a
        single `logger.warning` and returned None. Both outcomes then looked
        identical from outside: a rejected URL and a successful adoption both
        produced a sync that reported success, so an operator whose library
        stopped migrating had nothing to see. Refusing is correct; refusing
        silently is how the refusal gets rediscovered as "skills stopped
        working".

        A NEW CALL SITE MUST CHOOSE `steady_state` EXPLICITLY — it picks the
        severity of the reading.

        Two classes of refusal share this emitter (#2744), and since #3246 one
        subject — `skills_legacy_adoption:<sha256(url)[:12]>` on the
        `_skills-sync` host — so a URL has at most one pending row:

        * A genuine FAILURE — the URL failed validation, or adoption threw.
          `priority: "high"`, `logger.error`. A repeat is visible AS a repeat
          through the row's seen count and last-seen time, not as a new row.
        * The STEADY STATE — "this install already has sources, so it is past
          migration": the designed resting state of every migrated install whose
          legacy key lingers, not a failure. `priority: "low"`, `logger.info`.
          A person's dismissal holds through the seam's snooze window.

        The kind's id prefix stays in
        `operator_queue_service._RESERVED_ID_PREFIXES`, so an agent cannot
        pre-create one of these rows (the #1632 C2 class); that tuple also
        drives `is_platform_minted`. The key is the sha256 of the URL, never
        the URL itself: a raw URL is not id-shaped and could carry a PAT.

        The volume bound: the only input is the `skills_library_url` setting,
        which `routers/settings.py` blocks on the generic settings PUT
        (`LEGACY_SKILLS_LIBRARY_KEYS`, 422) and no other writer reaches — so no
        agent can drive it. ent#236's auto-sync calls the same `sync_library()`
        unattended on a 300s-86400s timer, which is why one row per URL matters.

        The echoed URL is SCRUBBED (#2744). Naming what was refused is the whole
        point of the alarm, but `EmbeddedCredentialError` is a `ValueError`
        subclass, so the validation-reject branch is exactly the one a
        PAT-bearing URL reaches — and the raw value used to land at ERROR in the
        Vector-captured log and, durably, in `operator_queue.context` (SQLite,
        every backup, rendered in the Operating Room). Invariant #12. The HASH
        is still taken over the raw value: scrubbing first would collide two
        different tokens on one repo.
        """
        safe_url = strip_url_credentials(url)
        if steady_state:
            logger.info(f"[ent#346] {message} (url={safe_url})")
        else:
            logger.error(f"[ent#346] {message} (url={safe_url})")
        try:
            from services import platform_alerts

            # #3246: one platform condition per URL — `sha256(raw url)[:12]`
            # (computed INSIDE the try: a non-str setting value raises here and
            # degrades to a warning, the fail-soft guarantee). Both branches
            # share the subject, so a repeat — steady-state or a genuine
            # failure — updates the one pending row (seen count, latest
            # message and priority) instead of filing a second, and the row is
            # ended by the platform when adoption succeeds or the setting is
            # removed (`_clear_adoption_alert` / `_reconcile_adoption_alerts`).
            platform_alerts.observe(
                RECONCILE_ALARM_AGENT_NAME, "skills_legacy_adoption",
                self._adoption_alert_key(url),
                priority="low" if steady_state else "high",
                title="Legacy skills-library adoption refused",
                question=message,
                context={
                    "alert_type": "skills_legacy_adoption_refused",
                    "url": safe_url,
                },
            )
        except Exception as e:  # noqa: BLE001 — the alarm is decorative
            logger.warning(f"could not raise skills adoption alarm: {e}")

    @staticmethod
    async def _audit_removal(
        agent_name: str, skill_names: List[str], result: Dict[str, Any], trigger: str
    ) -> None:
        """SEC-001 audit for a skill removal. Never raises."""
        try:
            from services.platform_audit_service import (
                platform_audit_service, AuditEventType,
            )
            await platform_audit_service.log(
                event_type=AuditEventType.CONFIGURATION,
                event_action="skill_removed",
                source="system" if trigger == "reconcile" else "api",
                target_type="agent",
                target_id=agent_name,
                details={
                    "trigger": trigger,
                    "skills": sorted(skill_names)[:50],
                    "removed": result.get("skills_removed", 0),
                    "failed": result.get("skills_failed", 0),
                },
            )
        except Exception:  # noqa: BLE001
            pass

    async def _restore_skill(
        self,
        agent_name: str,
        client,
        skill_name: str,
        tar_bytes: bytes,
        members: List[Tuple[str, bytes, int]],
        warnings: List[str],
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """POST one skill package to the agent restore primitive.

        404 (pre-#384 image) → legacy single-file SKILL.md fallback.

        #2914 invariant: **a directory the platform writes always carries the
        marker.** Marker-absence is what the inject path reads as "the agent
        authored this" and refuses to touch, so a platform write that leaves
        the marker behind would turn its own package into a permanent,
        unrepairable conflict on the next sync (the merge-train finding on
        #2920). Both marker-less paths are closed here: the legacy fallback
        writes the marker beside SKILL.md, and a restore that drops the marker
        member writes it back directly — and if the marker cannot be written,
        the write is reported `failed`, never a half-managed directory.
        Other failure → ONE repair retry as delete-dir + re-restore (a
        dir→file type transition wedges restore forever otherwise, because
        restore always fails before prune could remove the dir).
        """
        resp = await self._post_restore(agent_name, skill_name, tar_bytes)

        if resp is not None and resp.status_code == 404:
            return await self._legacy_fallback(client, skill_name, members, warnings, meta)

        if resp is None:
            # Transport failure (timeout / connection drop) — the agent may be
            # slow-but-alive with a WORKING skill install. Deleting the dir
            # here could destroy state the retry then fails to replace; only
            # an HTTP-level error (the dir→file wedge class) warrants repair.
            return {
                "success": False, "status": "failed", "files_written": 0,
                "error": "restore failed (transport)", "warnings": warnings,
            }

        if resp.status_code != 200:
            logger.warning(
                f"skill restore failed for {skill_name} on {agent_name} "
                f"({resp.status_code}); attempting delete-dir repair"
            )
            await self._delete_agent_file(client, f".claude/skills/{skill_name}")
            resp = await self._post_restore(agent_name, skill_name, tar_bytes)
            if resp is None or resp.status_code != 200:
                error = "restore failed" if resp is None else (
                    f"restore failed ({resp.status_code}): {resp.text[:300]}"
                )
                return {
                    "success": False, "status": "failed", "files_written": 0,
                    "error": error, "warnings": warnings,
                }
            warnings.append("repair_reinjected")

        try:
            body = resp.json()
        except ValueError:
            body = {}
        restored = body.get("restored") or []
        # Honest write accounting: files_written = what the agent CONFIRMED
        # restoring; anything we sent that didn't land is a named warning.
        meta_path = f".claude/skills/{skill_name}/{pkg.META_FILENAME}"
        sent = {arcname for arcname, _c, _m in members}
        sent.add(meta_path)
        for missing in sorted(sent - set(restored)):
            warnings.append(f"restore_skipped:{missing}")
        if meta_path not in restored:
            # #2914: the package landed but its marker did not. Left like this
            # the directory reads as agent-authored forever; write the marker
            # back directly, and if that cannot be done say the injection
            # FAILED — a marker-less platform dir is worse than a retry.
            if not await self._write_marker(client, skill_name, meta):
                return {
                    "success": False, "status": "failed",
                    "files_written": len(restored),
                    "error": "marker_not_written: the package landed but "
                             f"{pkg.META_FILENAME} could not be written; the "
                             "directory would read as agent-authored on the next sync",
                    "warnings": warnings,
                }
            warnings.append("marker_written_directly")
        return {
            "success": True, "status": "injected",
            "files_written": len(restored), "warnings": warnings,
        }

    @staticmethod
    async def _write_marker(client, skill_name: str, meta: Optional[Dict[str, Any]]) -> bool:
        """Write `.trinity-skill.json` with one `write_file` (#2914). False on any failure."""
        try:
            result = await client.write_file(
                f".claude/skills/{skill_name}/{pkg.META_FILENAME}",
                json.dumps(meta or {}, indent=2),
            )
        except Exception as e:  # noqa: BLE001 — reported by the caller as a failed write
            logger.warning(f"skill marker write failed for {skill_name}: {e}")
            return False
        return bool(isinstance(result, dict) and result.get("success"))

    async def _post_restore(self, agent_name: str, skill_name: str, tar_bytes: bytes):
        """One multipart POST to /api/agent-server/restore (the #1169 shape)."""
        from services.agent_service.helpers import agent_http_request

        try:
            return await agent_http_request(
                agent_name,
                "POST",
                "/api/agent-server/restore",
                timeout=_RESTORE_TIMEOUT,
                files={"tarball": ("skill.tar", tar_bytes, "application/x-tar")},
                data={"paths": json.dumps([f".claude/skills/{skill_name}/**"])},
            )
        except Exception as e:  # noqa: BLE001 — transport errors → caller retries/repairs
            logger.warning(f"skill restore POST failed for {agent_name}: {e}")
            return None

    async def _legacy_fallback(
        self, client, skill_name: str, members: List[Tuple[str, bytes, int]],
        warnings: List[str], meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Pre-#384 image: write SKILL.md, plus the marker (#2914).

        The marker's manifest is what was actually written — SKILL.md alone —
        so a later prune on a newer image diffs against the truth, not against
        the package the old image could not take.
        """
        skill_md = next(
            (
                content for arcname, content, _m in members
                if arcname == f".claude/skills/{skill_name}/SKILL.md"
            ),
            None,
        )
        if skill_md is None:
            return {
                "success": False, "status": "failed", "files_written": 0,
                "error": "SKILL.md missing from package", "warnings": warnings,
            }
        if len(members) > 1:
            warnings.append("multi_file_dropped_old_image")
        try:
            result = await client.write_file(
                f".claude/skills/{skill_name}/SKILL.md",
                skill_md.decode("utf-8", errors="replace"),
            )
        except AgentClientError as e:
            return {
                "success": False, "status": "failed", "files_written": 0,
                "error": str(e), "warnings": warnings,
            }
        if not result.get("success"):
            return {
                "success": False, "status": "failed", "files_written": 0,
                "error": result.get("error", "Write failed"), "warnings": warnings,
            }
        legacy_meta = dict(meta or {})
        legacy_meta["manifest"] = [f".claude/skills/{skill_name}/SKILL.md"]
        if not await self._write_marker(client, skill_name, legacy_meta):
            # Undo the half-write rather than leave a marker-less platform dir
            # that the next sync would refuse as agent-authored (best-effort:
            # the retry path rewrites SKILL.md anyway).
            await self._delete_agent_file(client, f".claude/skills/{skill_name}/SKILL.md")
            await self._delete_agent_file(client, f".claude/skills/{skill_name}")
            return {
                "success": False, "status": "failed", "files_written": 0,
                "error": f"marker_not_written: SKILL.md was written but {pkg.META_FILENAME} "
                         "could not be; the write was rolled back",
                "warnings": warnings,
            }
        return {
            "success": True, "status": "fallback", "files_written": 2,
            "warnings": warnings,
        }

    @staticmethod
    async def _delete_agent_file(client, path: str) -> bool:
        """DELETE one path via the agent server (protected-path guard applies)."""
        try:
            import urllib.parse
            encoded = urllib.parse.quote(path, safe='')
            resp = await client.delete(f"/api/files?path={encoded}")
            return resp.status_code in (200, 404)
        except Exception:  # noqa: BLE001
            return False

    async def _apply_dep_warnings(
        self,
        agent_name: str,
        contracts: Dict[str, Dict[str, Any]],
        results: Dict[str, Dict[str, Any]],
    ) -> None:
        """Fold declaration-only dep-check outcomes into per-skill warnings."""
        binaries: List[str] = []
        env_keys: List[str] = []
        for skill in contracts.values():
            requires = skill.get("requires") or {}
            binaries.extend(requires.get("binaries") or [])
            env_keys.extend(requires.get("env") or [])

        probe = None
        if binaries or env_keys:
            probe = await self._probe_dependencies(agent_name, binaries, env_keys)

        for name, skill in contracts.items():
            result = results.get(name)
            if result is None or result["status"] == "failed":
                continue
            requires = skill.get("requires") or {}
            if requires.get("packages"):
                result["warnings"].append("packages_not_checked")
            if not (requires.get("binaries") or requires.get("env")):
                continue
            if probe is None:
                result["warnings"].append("dep_check_skipped")
                continue
            for binary in requires.get("binaries") or []:
                if probe.get("binaries", {}).get(binary) is False:
                    result["warnings"].append(f"missing_binary:{binary}")
            for key in requires.get("env") or []:
                if probe.get("env", {}).get(key) is False:
                    result["warnings"].append(f"missing_env:{key}")

    async def _update_claude_md_skills_section(
        self,
        client,
        skill_names: List[str],
        results: Optional[Dict[str, Dict[str, Any]]] = None,
        via_sets: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        """
        Update CLAUDE.md with a Platform Skills section.

        This tells the agent what skills it has available so it can
        answer questions like "what skills do you have?" Missing-dep warnings
        are annotated so the agent knows a skill may be degraded.

        An EMPTY `skill_names` removes the section outright (ent#236): after the
        last skill is unassigned the agent must stop advertising slash commands
        it no longer has — rendering an empty bullet list would leave it telling
        Claude to invoke `/skill-name`.
        """
        try:
            lines = []
            for skill in sorted(skill_names):
                entry = f"- `/{skill}` - Use with /{skill} command"
                sets = (via_sets or {}).get(skill)
                if sets:
                    entry += f" (via {', '.join(sorted(sets))})"
                skill_result = (results or {}).get(skill) or {}
                missing = [
                    w.split(":", 1)[1]
                    for w in skill_result.get("warnings", [])
                    if w.startswith(("missing_binary:", "missing_env:"))
                ]
                if missing:
                    entry += f" — ⚠ missing: {', '.join(sorted(set(missing)))}"
                lines.append(entry)
            skills_list = "\n".join(lines)
            skills_section = f"""

## Platform Skills

This agent has the following skills installed in `~/.claude/skills/`:

{skills_list}

Use these skills by invoking their slash commands (e.g., `/{sorted(skill_names)[0] if skill_names else 'skill-name'}`).
"""

            # #4890: the write is a compare-and-swap on what was read, so it
            # can never erase what another writer (the instructions given at
            # creation, a person's edit) put in CLAUDE.md after this read. On
            # a 412 it re-reads once and rebuilds the section on the new text;
            # a second 412 leaves CLAUDE.md as the other writer made it.
            for _attempt in range(2):
                # Read current CLAUDE.md (path is relative to /home/developer)
                result = await client.read_file("CLAUDE.md")
                if not result.get("success"):
                    logger.warning(f"Could not read CLAUDE.md: {result.get('error')}")
                    return
                read_text = result.get("content") or ""
                content = self._claude_md_with_skills_section(
                    read_text, skill_names, skills_section)

                # Write back (path is relative to /home/developer)
                write_result = await client.write_file(
                    "CLAUDE.md", content,
                    if_match=hashlib.sha256(read_text.encode("utf-8")).hexdigest(),
                )
                if write_result.get("success"):
                    logger.info(f"Updated CLAUDE.md with {len(skill_names)} skills")
                    return
                if write_result.get("status_code") != 412:
                    logger.warning(f"Failed to update CLAUDE.md: {write_result.get('error')}")
                    return
            logger.warning(
                "CLAUDE.md changed twice while its Platform Skills section was "
                "being updated; left as it is")

        except Exception as e:
            logger.warning(f"Failed to update CLAUDE.md with skills: {e}")

    @staticmethod
    def _claude_md_with_skills_section(
        content: str, skill_names: List[str], skills_section: str,
    ) -> str:
        """`content` with its Platform Skills section replaced by
        `skills_section`, or removed when `skill_names` is empty (ent#236)."""
        # Remove existing Platform Skills section if present — anchored on
        # a line boundary so `### Platform Skills` never false-matches.
        marker = re.search(r"(?m)^## Platform Skills\s*$", content)
        if marker:
            start_idx = marker.start()
            rest = content[marker.end():]
            next_section = re.search(r"(?m)^## ", rest)
            if next_section:
                content = content[:start_idx].rstrip() + "\n\n" + rest[next_section.start():]
            else:
                content = content[:start_idx].rstrip()

        # Append skills section — unless there is nothing left to advertise,
        # in which case the strip above IS the whole update (ent#236).
        if skill_names:
            content = content.rstrip() + skills_section
        else:
            content = content.rstrip() + "\n"
        return content


# Global service instance
skill_service = SkillService()
