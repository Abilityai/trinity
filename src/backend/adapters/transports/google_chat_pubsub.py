"""Google Chat Pub/Sub pull transport (GCHAT-001) — outbound only.

A Google Chat app configured with a Cloud Pub/Sub connection publishes every
interaction event to a topic. This transport PULLS the app's subscription over
the Pub/Sub REST API, so no public URL or inbound connection is needed — the
reason it is the primary transport (installs on a VPN-only network work).

Per binding (one Chat app per agent, `google_chat_bindings`):

1. **Leader lease.** Every uvicorn worker starts this transport (see
   `architecture/background-services.md`). Only the holder of the Redis lease
   `gchat:pull:leader:<agent>` pulls that binding's subscription (SET NX with a
   TTL, refreshed by the holder on every cycle, released on stop). The lease
   fails OPEN: with Redis unreachable every worker pulls, which is safe because
   Pub/Sub hands each outstanding message to one puller and step 3 still holds
   each Chat message to one turn.
2. **Decode + judge.** Each received message is decoded and judged by the
   adapter (bot loop guard, space/DM/email allow-lists). Poison data, ignored
   events and refusals are acked — redelivery would not change the answer —
   and refusals plus membership changes are audited with the sender's email.
3. **Claim, hand off, then ack.** An accepted message is claimed in the durable
   idempotency store keyed on its Chat message name (scope
   `google_chat:<agent>`), handed to the message router as a running task, and
   only then acked. A failure before the handoff (claim error, evaluation
   error) leaves the message un-acked so Pub/Sub redelivers it after the ack
   deadline. A replayed claim (Pub/Sub redelivery, or the same message arriving
   both as an @mention event and a Workspace Events message) is acked and
   dropped. The claim is completed when the router finishes the turn.

HTTP endpoint mode (seam, not built): an install with public ingress could
instead point the Chat app at an HTTPS endpoint. That transport would verify
Google's signed bearer token on each request (issuer
`chat@system.gserviceaccount.com`, audience = the configured project number or
endpoint URL, signature against Google's published certificates), then call the
same `GoogleChatAdapter.evaluate` and the same claim/handoff path as
`process_received` with the request body as the event.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Callable, Dict, Optional, Tuple

from adapters.google_chat_adapter import (
    REFUSAL_VERDICTS,
    BindingView,
    GoogleChatDecodeError,
    decode_pubsub_message,
)
from adapters.transports.base import ChannelTransport

logger = logging.getLogger(__name__)

LEASE_PREFIX = "gchat:pull:leader:"
LEASE_TTL_SECONDS = 90
LEASE_RETRY_SECONDS = 15
RECONCILE_SECONDS = 30
IDLE_SLEEP_SECONDS = 2
BACKOFF_MIN_SECONDS = 5
BACKOFF_MAX_SECONDS = 300
MAX_MESSAGES_PER_PULL = 10


def lease_key(agent_name: str) -> str:
    return f"{LEASE_PREFIX}{agent_name}"


def idempotency_scope(agent_name: str) -> str:
    return f"google_chat:{agent_name}"


def claim_message(agent_name: str, message_name: str):
    """Claim a Chat message name in the durable idempotency store (24 h window)."""
    from services import idempotency_service

    return idempotency_service.begin(idempotency_scope(agent_name), message_name)


def complete_message(decision) -> None:
    from services import idempotency_service

    idempotency_service.complete(decision, None, {"handled": True})


def _default_redis():
    from redis_breaker_util import get_breaker_redis

    return get_breaker_redis()


def _default_bindings():
    from database import db

    return db.get_all_google_chat_bindings(enabled_only=True)


def _default_binding(agent_name: str):
    from database import db

    return db.get_google_chat_binding(agent_name)


def _default_credentials(agent_name: str):
    from database import db

    return db.get_google_chat_credentials(agent_name)


def _default_event(agent_name: str) -> None:
    from database import db

    db.record_google_chat_event(agent_name)


def _default_error(agent_name: str, error: Optional[str]) -> None:
    from database import db

    db.record_google_chat_error(agent_name, error)


async def _default_audit(**kwargs) -> None:
    from services.platform_audit_service import platform_audit_service

    await platform_audit_service.log(**kwargs)


class GoogleChatPubSubTransport(ChannelTransport):
    """Pulls each enabled binding's Pub/Sub subscription under a leader lease."""

    def __init__(
        self,
        adapter,
        router,
        *,
        bindings_fn: Optional[Callable] = None,
        binding_fn: Optional[Callable] = None,
        credentials_fn: Optional[Callable] = None,
        token_fn: Optional[Callable] = None,
        pull_fn: Optional[Callable] = None,
        ack_fn: Optional[Callable] = None,
        claim_fn: Optional[Callable] = None,
        complete_fn: Optional[Callable] = None,
        audit_fn: Optional[Callable] = None,
        event_fn: Optional[Callable] = None,
        error_fn: Optional[Callable] = None,
        redis_fn: Optional[Callable] = None,
        worker_id: Optional[str] = None,
    ):
        super().__init__(adapter, router)
        from services import google_chat_service

        self.bindings_fn = bindings_fn or _default_bindings
        self.binding_fn = binding_fn or _default_binding
        self.credentials_fn = credentials_fn or _default_credentials
        self.token_fn = token_fn or adapter.access_token_for
        self.pull_fn = pull_fn or google_chat_service.pull
        self.ack_fn = ack_fn or google_chat_service.acknowledge
        self.claim_fn = claim_fn or claim_message
        self.complete_fn = complete_fn or complete_message
        self.audit_fn = audit_fn or _default_audit
        self.event_fn = event_fn or _default_event
        self.error_fn = error_fn or _default_error
        self.redis_fn = redis_fn or _default_redis
        self.worker_id = worker_id or f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._loops: Dict[str, asyncio.Task] = {}
        self._tasks: set = set()
        self._supervisor: Optional[asyncio.Task] = None

    # -- lease ------------------------------------------------------------------

    def try_acquire_lease(self, agent_name: str) -> bool:
        """Take or refresh this binding's lease. Fail-open on Redis errors."""
        try:
            r = self.redis_fn()
            if r is None:
                return True
            key = lease_key(agent_name)
            if r.set(key, self.worker_id, nx=True, ex=LEASE_TTL_SECONDS):
                return True
            if r.get(key) == self.worker_id:
                r.expire(key, LEASE_TTL_SECONDS)
                return True
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("[google-chat] lease check failed open (%s)", type(exc).__name__)
            return True

    def release_lease(self, agent_name: str) -> None:
        try:
            r = self.redis_fn()
            key = lease_key(agent_name)
            if r is not None and r.get(key) == self.worker_id:
                r.delete(key)
        except Exception:  # noqa: BLE001
            pass

    # -- one message ------------------------------------------------------------

    async def _audit(self, **kwargs) -> None:
        try:
            await self.audit_fn(**kwargs)
        except Exception as e:  # noqa: BLE001 - audit must never stop the channel
            logger.warning("[google-chat] audit write failed: %s", type(e).__name__)

    def _audit_kwargs(self, action: str, view: BindingView, email: Optional[str], details: dict) -> dict:
        from services.platform_audit_service import AuditEventType

        return dict(
            event_type=AuditEventType.AUTHORIZATION,
            event_action=action,
            source="google_chat",
            actor_email=email,
            target_type="agent",
            target_id=view.agent_name,
            details=details,
        )

    async def process_received(self, view: BindingView, received: dict) -> Tuple[bool, bool]:
        """Handle one Pub/Sub message. Returns (ack, dispatched)."""
        message_id = ((received or {}).get("message") or {}).get("messageId")
        try:
            event = decode_pubsub_message(received)
        except GoogleChatDecodeError as e:
            logger.warning("[google-chat] dropping undecodable Pub/Sub message %s for %s: %s",
                           message_id, view.agent_name, e)
            return True, False
        if event is None:
            return True, False

        etype = event.get("type")
        if etype in ("ADDED_TO_SPACE", "REMOVED_FROM_SPACE"):
            user = event.get("user") or {}
            space = (event.get("space") or {}).get("name")
            logger.info("[google-chat] %s: %s for agent %s", etype, space, view.agent_name)
            await self._audit(**self._audit_kwargs(
                f"google_chat_{etype.lower()}", view, (user.get("email") or "").lower() or None,
                {"space": space, "allowed": space in set(view.allowed_spaces)},
            ))
            return True, False

        try:
            message, verdict = self.adapter.evaluate({"event": event, "binding": view})
        except Exception as e:  # noqa: BLE001 - leave it un-acked; Pub/Sub redelivers
            logger.error("[google-chat] could not evaluate message %s for %s: %s",
                         message_id, view.agent_name, e)
            return False, False

        if message is None:
            if verdict in REFUSAL_VERDICTS:
                msg = event.get("message") or {}
                sender = msg.get("sender") or event.get("user") or {}
                email = (sender.get("email") or (event.get("user") or {}).get("email") or "").lower() or None
                space = (event.get("space") or {}).get("name") or (msg.get("space") or {}).get("name")
                logger.info("[google-chat] refused message for %s: %s (space=%s)", view.agent_name, verdict, space)
                await self._audit(**self._audit_kwargs(
                    "google_chat_inbound_refused", view, email,
                    {"verdict": verdict, "space": space, "message_name": msg.get("name")},
                ))
            return True, False

        name = message.metadata.get("message_name") or f"pubsub:{message_id}"
        try:
            decision = await asyncio.to_thread(self.claim_fn, view.agent_name, name)
        except Exception as e:  # noqa: BLE001 - not handed off: do not ack
            logger.error("[google-chat] could not claim %s for %s: %s", name, view.agent_name, e)
            return False, False
        if getattr(decision, "replay", False):
            logger.info("[google-chat] duplicate delivery of %s for %s; dropped", name, view.agent_name)
            return True, False

        task = asyncio.create_task(self._dispatch(view.agent_name, message, decision))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await self._audit(**self._audit_kwargs(
            "google_chat_inbound_accepted", view, message.metadata.get("sender_email"),
            {"space": message.channel_id, "thread": message.thread_id, "message_name": name,
             "dm": bool(message.metadata.get("is_dm"))},
        ))
        return True, True

    async def _dispatch(self, agent_name: str, message, decision) -> None:
        try:
            await self.router.handle_message(self.adapter, message)
        except Exception as e:  # noqa: BLE001 - the router logs its own failures
            logger.error("[google-chat] router failed for %s: %s", agent_name, e, exc_info=True)
        finally:
            try:
                await asyncio.to_thread(self.complete_fn, decision)
            except Exception:  # noqa: BLE001
                logger.warning("[google-chat] idempotency complete failed for %s", agent_name)
            try:
                await asyncio.to_thread(self.event_fn, agent_name)
            except Exception:  # noqa: BLE001
                pass

    async def drain(self) -> None:
        """Wait for every in-flight router task (tests and graceful stop)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # -- one cycle --------------------------------------------------------------

    async def run_once(self, binding: dict) -> Optional[dict]:
        """One leader-gated pull/handle/ack cycle. None when not the leader."""
        agent = binding["agent_name"]
        if not await asyncio.to_thread(self.try_acquire_lease, agent):
            return None
        creds = await asyncio.to_thread(self.credentials_fn, agent)
        if not creds or not creds.get("subscription"):
            raise RuntimeError("binding has no readable credentials")
        subscription = creds["subscription"]
        token = await self.token_fn(agent)
        received = await self.pull_fn(token, subscription, max_messages=MAX_MESSAGES_PER_PULL)
        view = BindingView.from_binding(binding)
        ack_ids = []
        dispatched = 0
        for r in received:
            ack, did = await self.process_received(view, r)
            if ack and r.get("ackId"):
                ack_ids.append(r["ackId"])
            dispatched += 1 if did else 0
        if dispatched:
            # Let the router tasks start before the ack goes out.
            await asyncio.sleep(0)
        if ack_ids:
            await self.ack_fn(token, subscription, ack_ids)
        return {"pulled": len(received), "acked": len(ack_ids), "dispatched": dispatched}

    # -- lifecycle --------------------------------------------------------------

    async def _binding_loop(self, agent_name: str) -> None:
        backoff = 0
        while self._running:
            binding = await asyncio.to_thread(self.binding_fn, agent_name)
            if not binding or not binding.get("enabled", True):
                return
            try:
                stats = await self.run_once(binding)
                if stats is None:
                    await asyncio.sleep(LEASE_RETRY_SECONDS)
                    continue
                if backoff:
                    backoff = 0
                    await asyncio.to_thread(self.error_fn, agent_name, None)
                if stats["pulled"] == 0:
                    await asyncio.sleep(IDLE_SLEEP_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep the channel alive, back off
                backoff = min(max(backoff * 2, BACKOFF_MIN_SECONDS), BACKOFF_MAX_SECONDS)
                logger.warning("[google-chat] pull cycle failed for %s (retry in %ss): %s",
                               agent_name, backoff, e)
                try:
                    await asyncio.to_thread(self.error_fn, agent_name, str(e))
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(backoff)

    async def reconcile(self) -> None:
        """Start a loop for every enabled binding; stop loops for the rest."""
        bindings = await asyncio.to_thread(self.bindings_fn)
        wanted = {b["agent_name"] for b in bindings if b.get("enabled", True)}
        for agent in list(self._loops):
            task = self._loops[agent]
            if agent not in wanted or task.done():
                if not task.done():
                    task.cancel()
                self._loops.pop(agent, None)
                if agent not in wanted:
                    await asyncio.to_thread(self.release_lease, agent)
        for agent in wanted:
            if agent not in self._loops:
                self._loops[agent] = asyncio.create_task(self._binding_loop(agent))

    async def _supervise(self) -> None:
        while self._running:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error("[google-chat] reconcile failed: %s", e)
            await asyncio.sleep(RECONCILE_SECONDS)

    @property
    def is_connected(self) -> bool:
        return self._running and any(not t.done() for t in self._loops.values())

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._supervisor = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        self._running = False
        tasks = [t for t in [self._supervisor, *self._loops.values()] if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for agent in list(self._loops):
            await asyncio.to_thread(self.release_lease, agent)
        self._loops = {}
        self._supervisor = None


_transport: Optional[GoogleChatPubSubTransport] = None


def set_transport(transport: Optional[GoogleChatPubSubTransport]) -> None:
    global _transport
    _transport = transport


def get_transport() -> Optional[GoogleChatPubSubTransport]:
    return _transport
