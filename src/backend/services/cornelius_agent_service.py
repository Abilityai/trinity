"""
Cornelius Agent Service — first-run seeding of the default Cornelius agent (ent#107).

Cornelius is Trinity's flagship "second brain" / knowledge-base agent and the
showcase for the Brain Orb (the Self-Rendering Mind page). This service bundles it
into the default install: a fresh Trinity comes up with a working, Brain-Orb-enabled
Cornelius present, zero manual steps.

Unlike the system agent (`system_agent_service.py`) — a privileged, deletion-protected
orchestrator recreated on EVERY boot — Cornelius is a NORMAL owned/deletable agent
seeded exactly ONCE on a genuinely-fresh install:

  * Provisioned from the PUBLIC upstream template `github:Abilityai/cornelius` via
    the ordinary create path, cloned anonymously (source-mode, no PAT) on the
    trinity-enterprise#123 tokenless path. `AgentConfig.source_mode` defaults True,
    which is what that path requires.

    This was a bundled `local:cornelius` snapshot until #1656. The local bundle was
    originally chosen because the dynamic-github branch hard-required a system PAT
    even for a public repo — trinity-enterprise#123 removed exactly that constraint.
    Vendoring was also the direct cause of two shipped first-run defects (#1646
    phantom skills/capabilities, #1656 dead wikilinks in the seed vault): a snapshot
    that silently drifts from the prose describing it. Seeding from source retires
    that failure class, and makes the template's `semantic_search` capability real —
    `resources/local-brain-search/` ships upstream but was never vendored, which is
    why #1646 had to trim the claim.

    A boot-time clone is NOT a startup SPOF: seeding is a fire-and-forget background
    task that never blocks its caller, and a failed pass deliberately leaves the
    seeded flag unset (see below) so the next boot retries. There is no offline
    install to protect — building the agent base image alone requires apt/npm/Go
    downloads, and an agent with no route to the Anthropic API is inert regardless.
  * First-run-only: a durable `cornelius_seeded` system-setting is the "already done"
    marker. A user who DELETES Cornelius is NOT re-provisioned (the flag stays set) —
    the opposite of the system agent's resurrect-every-boot behaviour.
  * Fresh-install scoped: skipped when any non-system agent already exists, so
    upgrading an established fleet never spawns a surprise container.
  * Redis SETNX lock guards the `--workers 2` double-provision race (fail-open, mirrors
    the #1464 monitoring leader-lock rationale). `create`'s own 409-on-exists is the
    final backstop.
  * Enables the Brain Orb platform flag by default, existence-guarded so an admin who
    deliberately turned it OFF is never overridden.

Two fire-and-forget call sites (neither ever blocks its caller):
  1. setup-completion (`routers/setup.py`) — fresh installs, right after the admin
     account is created, so the owner exists. Runs as a FastAPI BackgroundTask.
  2. lifespan safety-net (`main.py`) — upgrades of already-set-up fresh/empty installs;
     backgrounded via `asyncio.create_task`.
"""
import logging
from typing import Optional

from database import db
from utils.admin_identity import admin_username
from models import AgentConfig, User
from services import docker_service
from redis_breaker_util import get_breaker_redis, SingleFlightLock

logger = logging.getLogger(__name__)

CORNELIUS_AGENT_NAME = "cornelius"
CORNELIUS_TEMPLATE = "github:Abilityai/cornelius"

# trinity-enterprise#1416: the Chief of Staff, the second agent a fresh install
# comes with. Same public-template, tokenless, pull-only rules as Cornelius; a
# separate durable flag so the two seeds succeed, fail and retry independently.
CHIEF_OF_STAFF_AGENT_NAME = "corbin"
CHIEF_OF_STAFF_TEMPLATE = "github:Abilityai/corbin"

# trinity-enterprise#1416: memory limits for the two seeded agents. These are
# Docker `mem_limit` caps, never reservations: an idle agent uses far less, and
# a cap only bounds one runaway turn. The Brain keeps its template's own 4g —
# measured on a dev instance, one PDF intake over the seed library peaked at
# 3.19 GB, so a 2g cap would kill it mid-intake. The Chief of Staff is capped
# at 2g (measured ~230 MB in use). `crud._apply_memory_ceiling` only ever
# lowers a template's declaration, never raises it.
CORNELIUS_MEMORY_CEILING = "4g"
CHIEF_OF_STAFF_MEMORY_CEILING = "2g"

# Durable "already seeded" marker (system_settings KV — no migration).
_SEEDED_FLAG = "cornelius_seeded"
CHIEF_OF_STAFF_SEEDED_FLAG = "chief_of_staff_seeded"
# Brain Orb platform flag we default-on at seed time (existence-guarded).
_BRAIN_ORB_FLAG = "brain_orb_enabled"

# Cross-worker provisioning lock (defends the prod `--workers 2` double-provision
# race). TTL covers a slow container create but auto-expires so a crashed
# provisioner lets a later boot retry. Fail-open when Redis is down.
_PROVISION_LOCK_KEY = "cornelius:provision"
_CHIEF_OF_STAFF_LOCK_KEY = "chief_of_staff:provision"
_PROVISION_LOCK_TTL = 300  # seconds


class CorneliusAgentService:
    """Seeds one default agent exactly once on a fresh install.

    Parametrised since trinity-enterprise#1416: the same rules seed Cornelius
    (the Company Brain) and the Chief of Staff. The defaults are Cornelius's,
    so `CorneliusAgentService()` is unchanged for every existing caller.
    """

    def __init__(
        self,
        agent_name: str = CORNELIUS_AGENT_NAME,
        template: str = CORNELIUS_TEMPLATE,
        seeded_flag: str = _SEEDED_FLAG,
        lock_key: str = _PROVISION_LOCK_KEY,
        label: str = "Cornelius",
        memory_ceiling: Optional[str] = CORNELIUS_MEMORY_CEILING,
        enables_brain_orb: bool = True,
        display_label: Optional[str] = "Company Brain",
    ):
        self.agent_name = agent_name
        self.template = template
        self.seeded_flag = seeded_flag
        self.lock_key = lock_key
        self.label = label
        self.memory_ceiling = memory_ceiling
        self.enables_brain_orb = enables_brain_orb
        # trinity-enterprise#1416: what the Grid card and every other surface
        # shows (the ent#181 display label, set by the create path); the slug
        # stays the agent's name and is shown beside it. The person can rename it.
        self.display_label = display_label

    async def ensure_seeded(self, fresh: Optional[bool] = None) -> dict:
        """
        Seed the default Cornelius agent if — and only if — this is a genuinely
        fresh install that hasn't been seeded yet.

        Idempotent and safe to call from multiple triggers / workers. Never raises:
        returns a result dict (mirrors `system_agent_service.ensure_deployed`) so a
        background task or lifespan caller can't be broken by provisioning failure.

        Args:
            fresh: Precomputed first-run verdict (trinity-enterprise#124). The
                orchestrator (`system_seed_service.ensure_first_run_seeded`)
                computes freshness ONCE and passes it to every seeder — without
                this, agents created by a sibling seeder poison this service's
                own count on a retry pass (a failed Cornelius would self-mark
                seeded after the starter fleet lands). `None` preserves the
                legacy behavior: compute from `count_non_system_agents()`.
        """
        result = {"agent_name": self.agent_name, "action": None, "status": None, "message": None}

        # 0. Docker required (demo mode has no containers).
        if docker_service.get_docker_client() is None:
            return self._skip(result, "docker_unavailable", f"Docker not available — skipping {self.label} seed")

        # 1. Already seeded? Durable flag survives a user deleting the agent, so we
        #    never resurrect a deliberately-removed Cornelius.
        if db.get_setting_value(self.seeded_flag, "false") == "true":
            return self._skip(result, "none", f"{self.label} already seeded")

        # 2. Fresh-install only. Any pre-existing non-system agent means this is an
        #    established install being upgraded — do NOT surprise it with a heavy
        #    container. Mark seeded so we stop re-checking every boot.
        #    A precomputed verdict (ent#124 orchestrator) replaces the live count so
        #    sibling-seeded agents can't flip a genuinely-fresh install to "not fresh".
        if fresh is None:
            try:
                fresh = db.count_non_system_agents() == 0
            except Exception as e:  # never let a count query break startup
                logger.warning("%s seed: non-system agent count failed (%s) — skipping this pass", self.label, e)
                return self._skip(result, "skipped_error", f"agent count failed: {e}")
        if not fresh:
            try:
                db.set_setting(self.seeded_flag, "true")
            except Exception as e:  # preserve the never-raises contract
                logger.warning("%s seed: failed to persist seeded flag (%s)", self.label, e)
                return self._skip(result, "skipped_error", f"flag write failed: {e}")
            return self._skip(
                result, "skipped_not_fresh",
                "Existing agents present — not a fresh install; marking seeded without provisioning",
            )

        # 3. Owner must exist. On a truly-fresh pre-setup boot the admin row is not
        #    created until first-time setup completes; skip WITHOUT setting the flag
        #    so the setup-completion trigger (or a later boot) retries.
        admin_row = db.get_user_by_username(admin_username())
        if not admin_row:
            return self._skip(
                result, "deferred",
                f"Admin user not present yet (pre-setup) — deferring {self.label} seed",
            )

        # 4. Cross-worker lock (fail-open). Only the winner provisions this
        #    pass. The lock is LOCAL to the pass (never on this singleton) so
        #    its ownership-checked release can never delete a *successor's*
        #    live lock — the pre-#1920 constant-"1" + unconditional-delete bug
        #    it shared verbatim with system_seed_service.
        lock = self._acquire_lock()
        if lock is None:
            return self._skip(result, "skipped_locked", f"Another worker is provisioning {self.label}")

        try:
            admin_user = User(
                id=admin_row["id"],
                username=admin_row["username"],
                email=admin_row.get("email"),
                role=admin_row.get("role", "admin"),
            )
            await self._provision(admin_user)
            # Default the Brain Orb ON for the install (existence-guarded).
            if self.enables_brain_orb:
                self._seed_brain_orb_flag()
            # Mark done only after a successful provision.
            db.set_setting(self.seeded_flag, "true")
            result.update(action="created", status="running",
                          message=(f"{self.label} agent seeded (Brain Orb enabled)"
                                   if self.enables_brain_orb else f"{self.label} agent seeded"))
            logger.info("%s agent seeded", self.label)
            return result
        except Exception as e:
            # A 409 is NOT self-evidently "already exists" (#1790). The create path
            # raises the same status for conditions under which NOTHING was created:
            # a leftover unclaimed workspace volume (#1667 — what a `down -v` then
            # re-setup leaves behind), volumes still owned by a renamed agent
            # (#1664), a fork destination already bound. Converging the durable flag
            # on one of those is unrecoverable: the flag suppresses every later
            # attempt, so the install stays permanently Cornelius-less while
            # claiming it was seeded (and `system_seed_service.ensure_first_run_
            # seeded()` then reads the install as not-fresh). Confirm the agent is
            # actually there before treating the 409 as convergence.
            status_code = getattr(e, "status_code", None)
            if status_code == 409:
                if self._agent_is_present():
                    db.set_setting(self.seeded_flag, "true")
                    if self.enables_brain_orb:
                        self._seed_brain_orb_flag()
                    return self._skip(result, "already_exists", f"{self.label} already exists (409) — marking seeded")
                # 409 with no agent behind it: a precondition blocked creation. Leave
                # the flag unset so the next boot retries — the usual cause (a
                # leftover `agent-cornelius-workspace`) is reclaimed on its own by
                # the #1581 orphan-volume sweep, so the retry converges unattended.
                result.update(
                    action="create_blocked", status="error",
                    message=f"{self.label} seed blocked (409, agent not created): {e}",
                )
                logger.error(
                    "%s seed blocked by a 409 that created no agent — flag left "
                    "unset so a later boot retries. Cause: %s", self.label, e,
                )
                return result
            # Any other failure: do NOT set the flag — retry on the next trigger/boot.
            result.update(action="create_failed", status="error",
                          message=f"Failed to seed {self.label}: {e}")
            logger.error("Failed to seed %s agent: %s", self.label, e)
            return result
        finally:
            self._release_lock(lock)

    async def _provision(self, admin_user: User) -> None:
        """Create the Cornelius agent from the public upstream template.

        Uses the ordinary service-layer create path (not the system agent's bespoke
        direct-Docker build), which gives Cornelius a normal, deletable agent
        lifecycle and routes the clone through the trinity-enterprise#123 tokenless
        public-repo path — anonymous, source-mode, no PAT (#1656).
        `request=None` — the HTTP request object is not dereferenced by the create
        path (verified).
        """
        # The routers FACADE, not `services.agent_service.crud` directly: the
        # facade injects `ws_manager`, and without one the `agent_created`
        # broadcast is a silent no-op — an already-open browser is never told
        # this agent exists. `system_service._default_create_agent_fn` documents
        # the same choice for the fleet seeder; taking the service door here
        # made Cornelius the one seeded agent that announced nothing.
        # Imported lazily to avoid a router/service import cycle at module load.
        from routers.agents import create_agent_internal

        config = AgentConfig(
            name=self.agent_name,
            template=self.template,
            # resources / tools / capabilities / runtime are read from the bundled
            # template.yaml inside create_agent_internal.
            # trinity-enterprise#705: pinned pull-only. The template is a SHARED
            # public upstream; the agent-default working branch would push this
            # agent's knowledge base into it whenever the resolved token happens
            # to have write access there (the ent#162 class).
            kind="deployment",
            source_mode=True,
            display_label=self.display_label,
        )
        # The template declares `fork_to_own: required` (2026-09-11), which the
        # clone path enforces by 400 for any caller that does not fork. The
        # seeder structurally cannot: it runs at first boot with no user present
        # and no token to fork with, so before this door every fresh install
        # ended with three agents and a "Cornelius seed failed" alert.
        #
        # What makes the door safe is the pin above, not the flag: the gate
        # exists to stop a push into the shared upstream, and a pull-only agent
        # has none. `_apply_fork_to_own` re-checks that shape itself, so this
        # flag cannot open the gate for a create that could push.
        kwargs = {"request": None, "allow_unforked_pull_only": True}
        if self.memory_ceiling:
            # trinity-enterprise#1416: a cap over the template's own declaration.
            kwargs["memory_ceiling"] = self.memory_ceiling
        await create_agent_internal(config, admin_user, **kwargs)

    def _agent_is_present(self) -> bool:
        """Is a Cornelius actually claiming the name? (#1790)

        Reuses the create path's own `agent_name_is_taken` — the predicate behind
        its 409 "Agent already exists" — rather than re-deriving one here, so the
        two can't drift when a new claim source is added (live row, soft-deleted
        row, container-only leftover).

        Fails toward RETRY: if the probe itself errors we report absent, so the
        flag stays unset. The two mistakes are not symmetric — a wrong "absent"
        costs one redundant create attempt that 409s again next boot, while a
        wrong "present" burns the durable flag and is unrecoverable without
        hand-editing `system_settings`. That asymmetry is the whole bug.
        """
        try:
            from services.agent_service.crud import agent_name_is_taken

            return agent_name_is_taken(self.agent_name)
        except Exception as e:  # noqa: BLE001 — never let the probe raise out of the handler
            logger.warning(
                "%s seed: presence probe failed (%s) — treating as absent so a later boot retries",
                self.label, e,
            )
            return False

    def _seed_brain_orb_flag(self) -> None:
        """Enable the Brain Orb platform flag by default — but only if no explicit
        value is stored, so an admin who turned it OFF is never overridden
        (`_resolve_bool_flag` treats a stored value as authoritative both ways)."""
        if db.get_setting_value(_BRAIN_ORB_FLAG, None) is None:
            db.set_setting(_BRAIN_ORB_FLAG, "true")
            logger.info("Brain Orb enabled by default (seeded %s=true)", _BRAIN_ORB_FLAG)

    def _acquire_lock(self):
        """Take the provisioning lock via the shared ownership-checked
        primitive (#1920). Returns a held ``SingleFlightLock`` when this pass
        may provision, or ``None`` when another worker holds it. Fail-open (no
        Redis → sole-worker behaviour).

        The returned lock is LOCAL to the pass — never stored on this
        singleton — so the release below is a compare-and-delete against a
        unique per-acquire token and can never remove a *successor's* live
        lock (the pre-#1920 constant-``"1"`` + unconditional ``delete`` bug,
        shared verbatim with system_seed_service)."""
        lock = SingleFlightLock(
            self.lock_key, _PROVISION_LOCK_TTL, client=get_breaker_redis()
        )
        return lock if lock.acquire() else None

    def _release_lock(self, lock) -> None:
        """Best-effort ownership-checked release so a legitimate retry isn't
        blocked for the TTL. Compare-and-delete: only our own token deletes."""
        if lock is not None:
            lock.release_if_owned()

    def _skip(self, result: dict, action: str, message: str) -> dict:
        result.update(action=action, status="skipped", message=message)
        logger.info("%s seed: %s", self.label, message)
        return result


# Global service instances
cornelius_agent_service = CorneliusAgentService()

# trinity-enterprise#1416: the Chief of Staff. Same seeding rules; no Brain Orb.
chief_of_staff_agent_service = CorneliusAgentService(
    agent_name=CHIEF_OF_STAFF_AGENT_NAME,
    template=CHIEF_OF_STAFF_TEMPLATE,
    seeded_flag=CHIEF_OF_STAFF_SEEDED_FLAG,
    lock_key=_CHIEF_OF_STAFF_LOCK_KEY,
    label="Chief of Staff",
    memory_ceiling=CHIEF_OF_STAFF_MEMORY_CEILING,
    enables_brain_orb=False,
    display_label="Chief of Staff",
)
