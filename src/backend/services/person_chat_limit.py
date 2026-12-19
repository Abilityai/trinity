"""How many chat turns one person may send one agent (ent#287,
trinity-enterprise#1752).

Two doors let a person send an agent a chat turn: the Workspace chat door, and
the chat route for a person signed in from an app. Both count here, on the same
keys, so a person has ONE budget per agent whichever door a turn came through.
The keys and the two limits live in this one place so they cannot drift apart.

Two tiers, because one is not enough:
  * burst (60s): well clear of what a person sends by hand, and set AT the
    20/min of the voice surfaces: chat must never be TIGHTER than /tts, or
    voice mode (one chat and one tts per turn) is refused on the chat leg first.
  * sustained (1h): the tier that bounds spend. 20/min alone still permits
    1200 turns an hour, which is no budget at all.

Env-tunable: the right ceiling depends on the people an instance serves, and an
operator must be able to loosen it without a release.

The person is an email address as the Workspace knows it (lower-case). A caller
who has no email for an account passes another value that no email can equal.
"""
import os

PORTAL_CHAT_BURST_LIMIT = int(os.getenv("PORTAL_CHAT_BURST_LIMIT", "20"))
PORTAL_CHAT_HOURLY_LIMIT = int(os.getenv("PORTAL_CHAT_HOURLY_LIMIT", "300"))

LIMIT_DETAIL = "Too many messages to this agent."


def enforce(person: str, agent_name: str) -> None:
    """Count one turn of ``person`` to ``agent_name``; 429 with ``Retry-After``
    past either limit. Call it after the caller's access to the agent is
    settled, so nobody can mint keys from a name they may not use."""
    from services import rate_limiter

    # Burst first: a rejected burst returns before the hourly window records a
    # hit, so a person held at the per-minute limit does not also burn their
    # hourly budget. (The converse costs one burst slot on an hourly rejection:
    # it decays in 60s and is not worth a two-phase commit.)
    rate_limiter.enforce(
        f"portal_chat:{person}:{agent_name}", PORTAL_CHAT_BURST_LIMIT, 60, detail=LIMIT_DETAIL
    )
    rate_limiter.enforce(
        f"portal_chat_hourly:{person}:{agent_name}", PORTAL_CHAT_HOURLY_LIMIT, 3600,
        detail=LIMIT_DETAIL,
    )
