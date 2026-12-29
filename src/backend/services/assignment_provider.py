"""Assignment gate — the OSS seam a registered module plugs role assignments into.

An *assignment* records which human fills which business role for an agent, and
which of those humans the agent primarily serves. Trinity core has no such
record: ``agent_ownership.owner_id`` is creator/infrastructure and
``agent_sharing`` is a flat per-email access grant. A registered module can own
that record; this module is the single hook point that lets the edition-agnostic
prompt path (``services/platform_prompt_service.py``) render it.

* No provider registered → :func:`resolve_assignment` returns ``None`` → the
  execution-context block renders exactly as before. Zero behavioural change.
* A provider registered → it answers with the resolved display name, the role
  id, the stakeholder list, and whether proactive contact is on file.

The provider holds the record and the policy. This module knows only the
*protocol*, and it is deliberately **synchronous**: ``compose_system_prompt`` is
a sync ``def`` called from async request handlers, so a provider that blocks on
I/O here stalls the worker's event loop. Providers are expected to answer from
memory.

    provider.assignment_for(agent_name: str, triggered_by: str | None)
        -> dict | None

with the answer shaped as::

    {
        "primary_user_display": str | None,   # display name, NEVER an email
        "role_id":              str | None,
        "stakeholders":         list[str] | None,
        "proactive_consent":    bool | None,
        "proactive_reachable":  bool | None,   # trinity-enterprise#1221
    }

``proactive_reachable`` answers a different question from consent: whether any
channel could deliver to the primary at all. ``False`` makes the line say so
instead of "permitted"; ``None`` (unknown, or a provider that predates the key)
renders exactly as before.

**The provider owns "never an email", not this module.** The validation below
checks *types*, not contents — a display name that happens to be an address is a
`str` and passes. The property has to be established where the value is resolved.

``triggered_by`` is passed through so a provider can suppress the answer for
audiences that must not see staff identities (anonymous public links, paid
chat, external portal turns). The seam does not decide that policy — it carries
the trigger label so the provider can.

**This module owns the failure handling**, not the provider (the ``mfa_gate`` /
``a2a_gate`` precedent): ``compose_system_prompt`` has no exception handler of
its own, and all three of its callers lose the execution-context block if this
raises — one of them loses the whole platform prompt. So a provider that raises,
**or that answers with a malformed shape**, degrades to ``None`` plus a warning.
A malformed shape needs its own check because ``try``/``except`` cannot see it:
a ``str`` where a list was promised iterates into single characters and silently
produces the *wrong* answer without raising.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Protocol, Tuple

from utils.role_id import ROLE_ID_RE

logger = logging.getLogger(__name__)

#: The most role ids one roster answer may carry (canon's own `MAX_ROLES`).
MAX_APPROVER_ROLES = 100

# The keys a provider answer may carry. Anything else is dropped — a provider
# cannot smuggle an unrendered field into the prompt path by adding a key.
_ANSWER_KEYS = ("primary_user_display", "role_id", "stakeholders", "proactive_consent",
                "proactive_reachable")
#: Keys whose only valid value is a real bool (``bool("false")`` is True).
_BOOL_KEYS = frozenset({"proactive_consent", "proactive_reachable"})


class AssignmentProvider(Protocol):
    def assignment_for(
        self, agent_name: str, triggered_by: Optional[str]
    ) -> Optional[dict]:
        ...

    # OPTIONAL (ent#638): what ``reader_email`` holds on ``agent_name`` — the
    # Workspace role card's "Your relationship" line reads it through
    # ``getattr`` so a provider that predates it is simply "no answer". Shaped as
    # ``{"kind": "primary"|"approver"|"collaborator"|"viewer", "role_id": str|None}``
    # or ``None``; anything else, or a raise, is treated as ``None`` by the
    # consumer (``services/seat_decision_service.reader_kind``). A display read
    # only: it grants no access, and the seat-decision reader gate does not
    # consult it (#3660; per-role reads are #3381).
    # def kinds_for(self, agent_name: str, reader_email: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#611): the people who fill ``role`` for
    # ``agent_name`` — how an agent-raised ask addressed ``to:`` a role reaches a
    # person. Read through ``getattr``: a provider that predates it (or answers
    # ``None``) leaves the core defaults in force (primary → the agent's owner,
    # operator → the operators, anything else refused). Shaped as
    # ``{"emails": [str, ...]}``; unlike ``assignment_for`` these ARE emails —
    # the value addresses a person, it is never rendered into a prompt.
    # def people_for(self, agent_name: str, role: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#811): which seat ``agent_name`` HOLDS itself or
    # SERVES through its primary, asked with no triggering user — the readiness
    # gate, the role card and the objective join ask on their own. Shaped as
    # ``{"case": "holds"|"serves"|"none", "role_id": str|None, "seats": [str]}``;
    # seat ids only, never a person. Read through ``getattr`` by
    # :func:`resolve_seat`, which answers "no seat" for every degraded case.
    # def seat_for(self, agent_name: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#814): the seat a run serves when it is
    # addressed to ``person_email`` — a shared companion serves several people
    # and each run serves the one it is for. Shaped as
    # ``{"role_id": str|None, "source": "holds"|"person"|"primary"|"none"}``;
    # a seat id, never a person. Read through ``getattr`` by
    # :func:`resolve_served_seat`, which falls back to :func:`resolve_seat`
    # (the primary's seat) for a provider that predates it.
    # def served_seat_for(self, agent_name: str, person_email: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#848): the people who FILL canon role
    # ``role_id`` on ``agent_name`` — how a skill gate whose approver is
    # ``role:<id>`` reaches a person. Only a `primary` / `approver` row seated in
    # the role fills it (a viewer or collaborator seated there does not decide).
    # Same shape as ``people_for`` — ``{"emails": [str, ...]}`` — read through
    # ``getattr`` by :func:`resolve_role_id_people`: a provider that predates it,
    # or answers ``None``, leaves the role unfilled (the gate refuses; there is
    # no owner fallback for a role id). ``role_id`` arrives lower-cased; match
    # it casefolded.
    # def people_for_role_id(self, agent_name: str, role_id: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#848): the canon role ids ``agent_name``'s own
    # roster names (any kind) — what the Skills tab picker lists after the kinds
    # and what a PUT checks a ``role:<id>`` against (`unknown_role`). Shaped as
    # ``{"roles": [{"id": str, "title": str | None}, ...]}``; ids only, never a
    # person. ``title`` is optional (no provider sends one yet — labels are the
    # humanised id until canon titles are cached platform-side). Read through
    # ``getattr`` by :func:`resolve_approver_roles`; ``None`` ⇒ role ids are not
    # available on this install (`approver_unavailable`). Reach and
    # ``viewer_fills`` are never taken from this answer: the gate map computes
    # them per role through the SAME function `enforce` uses (ent#754).
    # def approver_roles_for(self, agent_name: str) -> Optional[dict]: ...

    # OPTIONAL: whether an AGENT is on record as the holder of canon role
    # ``role_id``, as ``agent_name`` may be told it. ``{"holder": "self"}``
    # when ``agent_name`` holds the seat itself, ``{"holder": "agent"}`` when
    # another agent the provider lets it hear about does, ``{"holder": None}``
    # when none does. Never an agent's name: any other key is ignored here. A
    # held seat fills nothing: an agent never decides or answers for a role
    # (:func:`resolve_role_id_people` lists people only), so this answer is for
    # WORDING a refusal truthfully and is never an authorization input. Read
    # through ``getattr`` by :func:`resolve_role_holder`; a provider that
    # predates it leaves the refusal worded as before.
    # def role_holder_for(self, agent_name: str, role_id: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#1853): the AGENT that holds canon role
    # ``role_id``, so a report or a message to the role can be delivered to it.
    # ``{"agent": name}``, ``{"agent": agent_name}`` when the asking agent holds
    # it itself, or ``{"agent": None}`` when none does; ``None`` for no answer.
    # Unlike ``role_holder_for`` this NAMES the agent, whoever owns it: it is for
    # the backend only, which checks that the sender may call it and never puts
    # the name into a response. A delivery target, never a decider: it must not
    # be added to the people of a role. Read through ``getattr`` by
    # :func:`resolve_role_holder_agent`; a provider that predates it reads as "no
    # agent holds the seat".
    # def role_holder_agent_for(self, agent_name: str, role_id: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#1030): seat ``agent_name`` in canon role
    # ``role_id`` — the first WRITE on this seam, how a system manifest's
    # ``seat:`` reaches the record. The core has ALREADY judged the principal
    # before it calls this (create mode: an admin in a signed-in session;
    # apply: the person-only route's own gate), so ``created_by`` — the
    # caller's username — is attribution only. A provider must never re-judge
    # from it: an agent key resolves to its owner, so the name alone cannot
    # tell an agent from its admin. Answers ``{"changed": bool}`` or a refusal
    # of the write itself ``{"refused": code}``. Read through ``getattr`` by
    # :func:`write_seat`; a provider that predates it (or no provider) leaves
    # ``seat:`` unobserved and NOTHING writes a seat.
    # def set_seat(self, agent_name: str, role_id: str, created_by: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#1030): whether a PERSON fills the seat
    # ``role_id`` of ``kind`` on ``agent_name`` — the report a manifest's
    # ``person_seats:`` asks for. ``{"filled": bool}``; never a person — any
    # other key is dropped here. Read through ``getattr`` by
    # :func:`resolve_person_seat`; a provider that predates it leaves the
    # person seats unobserved. Nothing ever fills a person seat through it.
    # def person_seat_status(self, agent_name: str, role_id: str, kind: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#1174): the instance's recorded hub member's
    # seat ``role_id`` of ``kind`` on ``agent_name`` (which may not exist yet —
    # apply will create it). ``{"state": s}``, ``s`` one of
    # :data:`MEMBER_SEAT_STATES`: ``filled`` (seated AND shared), ``partial``
    # (one of the two), ``vacant``, ``differs`` (another person holds the
    # primary), ``no_member`` (none recorded) or ``entitlement_missing`` (the
    # module is not entitled; the answer's ``entitlement`` names which). Takes
    # no person and returns none. Read through ``getattr`` by
    # :func:`resolve_member_seat`.
    # def member_seat_status(self, agent_name: str, role_id: str, kind: str) -> Optional[dict]: ...

    # OPTIONAL (trinity-enterprise#1174): seat the RECORDED member on
    # ``agent_name`` and make the agent visible to them — the one person-seat
    # write on this seam. It takes no person: the module resolves who from its
    # own record, which only an interactive admin writes, so no caller can name
    # someone to share with. The core has already judged the principal
    # (`dependencies.can_seat_member`); ``created_by`` is attribution only.
    # Answers ``{"changed": bool, "shared": bool}`` or ``{"refused": code}``.
    # Read through ``getattr`` by :func:`write_member_seat`.
    # def seat_member(self, agent_name: str, role_id: str, kind: str, created_by: str) -> Optional[dict]: ...


_provider: Optional[AssignmentProvider] = None


def register_provider(provider: AssignmentProvider) -> None:
    """Register the assignment provider. Idempotent (last wins)."""
    global _provider
    _provider = provider
    logger.info("[assignment_provider] provider registered: %s", type(provider).__name__)


def get_provider() -> Optional[AssignmentProvider]:
    return _provider


def clear_provider() -> None:
    """Drop the provider — used by tests to restore the OSS no-op path.

    Mandatory rather than convenient: the test suite runs under
    ``pytest-randomly``, so a provider left registered by one test leaks into
    whichever test happens to run next.
    """
    global _provider
    _provider = None


def _validated(answer: Any, agent_name: str) -> Optional[Dict[str, Any]]:
    """Coerce a provider answer to the documented shape, or ``None``.

    Shape defects take the SAME degrade path as a raised error, because the
    alternative is worse: a wrong-typed field renders a wrong prompt line
    silently, and a silently-wrong prompt is harder to notice than a missing
    one.
    """
    if answer is None:
        return None
    if not isinstance(answer, Mapping):
        logger.warning(
            "[assignment_provider] provider returned %s (expected mapping/None); "
            "ignoring for %s",
            type(answer).__name__,
            agent_name,
        )
        return None

    out: Dict[str, Any] = {}
    for key in _ANSWER_KEYS:
        value = answer.get(key)
        if value is None:
            continue
        if key == "stakeholders":
            if not isinstance(value, (list, tuple)):
                logger.warning(
                    "[assignment_provider] provider returned %s for 'stakeholders' "
                    "(expected list/None); ignoring for %s",
                    type(value).__name__,
                    agent_name,
                )
                continue
            out[key] = [str(v) for v in value]
        elif key in _BOOL_KEYS:
            # A permission (or reachability) statement: only a real bool counts.
            # ``bool("false")`` is True, so coercion turned "not permitted" into
            # "permitted". Anything else is unresolved, and the renderer fails
            # closed on consent and renders reachability as unknown.
            if not isinstance(value, bool):
                logger.warning(
                    "[assignment_provider] provider returned %s for "
                    "%r (expected bool/None); treating as "
                    "unresolved for %s",
                    type(value).__name__,
                    key,
                    agent_name,
                )
                continue
            out[key] = value
        else:
            if not isinstance(value, str):
                logger.warning(
                    "[assignment_provider] provider returned %s for %r "
                    "(expected str/None); ignoring for %s",
                    type(value).__name__,
                    key,
                    agent_name,
                )
                continue
            out[key] = value
    return out or None


def _emails_from(answer: Any, method: str, agent_name: str, role: str) -> Optional[List[str]]:
    """The lower-cased, de-duplicated emails in a ``{"emails": [...]}`` answer,
    ``None`` for no answer or a malformed one (with a warning). Shared by the
    kind and the role-id reads so both normalise one way."""
    if answer is None:
        return None
    emails = answer.get("emails") if isinstance(answer, Mapping) else None
    if not isinstance(emails, (list, tuple)):
        logger.warning(
            "[assignment_provider] provider.%s returned %s for %s/%s "
            "(expected {'emails': [...]}); treating as no answer",
            method, type(answer).__name__, agent_name, role,
        )
        return None
    out: List[str] = []
    for value in emails:
        email = value.strip().lower() if isinstance(value, str) else ""
        if "@" in email and email not in out:
            out.append(email)
    return out


def resolve_role_people(agent_name: str, role: str, *, strict: bool = False) -> Optional[List[str]]:
    """The emails a registered provider says fill ``role`` on ``agent_name``, or
    ``None`` for no answer (trinity-enterprise#611).

    ``None`` covers every degraded case alike — no provider, a provider without
    the optional ``people_for`` method, an answer of ``None``, a raise, or a
    malformed shape — because the caller's fallback is the same for all of them:
    the core defaults. An empty list is a real answer ("nobody fills it").
    Addresses are lower-cased, de-duplicated in order, and must look like one.

    ``strict``: seats that could not be read raise here, for a caller that must
    tell "nobody" from "could not check" (abilityai/trinity-enterprise#1631).
    """
    state, people = read_role_people(agent_name, role)
    if strict and state == SEATS_UNREADABLE:
        raise RuntimeError(f"the seats for {role} on {agent_name} could not be read")
    return people


#: What :func:`read_role_people` found out, beside the people.
SEATS_ANSWERED = "answered"
SEATS_NO_MODULE = "no_module"
SEATS_UNREADABLE = "unreadable"


def read_role_people(agent_name: str, role: str) -> Tuple[str, Optional[List[str]]]:
    """:func:`resolve_role_people` with the reason kept
    (trinity-enterprise#1630): ``(SEATS_ANSWERED, people)``, where ``[]`` is a
    real "nobody fills it"; ``(SEATS_NO_MODULE, None)`` when nothing here keeps
    seats (no provider, no ``people_for``, or an answer of ``None``: not
    entitled); ``(SEATS_UNREADABLE, None)`` when the provider raised or its
    answer is malformed. A caller that decides who may APPROVE must not read an
    outage as "no seats are kept here": the core default would then hand the
    decision to the owner. Never raises.
    """
    provider = _provider
    people_for = getattr(provider, "people_for", None) if provider is not None else None
    if people_for is None:
        return SEATS_NO_MODULE, None
    try:
        answer = people_for(agent_name, role)
    except Exception:  # noqa: BLE001 — a provider bug must not break a create
        logger.warning(
            "[assignment_provider] provider.people_for failed for %s/%s",
            agent_name, role, exc_info=True,
        )
        return SEATS_UNREADABLE, None
    if answer is None:
        return SEATS_NO_MODULE, None
    people = _emails_from(answer, "people_for", agent_name, role)
    return (SEATS_UNREADABLE, None) if people is None else (SEATS_ANSWERED, people)


def resolve_role_id_people(agent_name: str, role_id: str, *,
                           strict: bool = False) -> Optional[List[str]]:
    """The emails a registered provider says fill canon role ``role_id`` on
    ``agent_name``, or ``None`` for no answer (trinity-enterprise#848).

    The same contract as :func:`resolve_role_people` — ``None`` for every
    degraded case (no provider, no ``people_for_role_id``, ``None``, a raise, a
    malformed shape), ``[]`` for a real "nobody" — but the caller's fallback
    differs: a role id has no owner default, so both refuse the gate.
    ``strict`` as on :func:`resolve_role_people`.
    """
    provider = _provider
    fn = getattr(provider, "people_for_role_id", None) if provider is not None else None
    if fn is None:
        return None
    try:
        answer = fn(agent_name, role_id)
    except Exception:  # noqa: BLE001 — a provider bug must never widen a gate
        if strict:
            raise
        logger.warning(
            "[assignment_provider] provider.people_for_role_id failed for %s/%s; "
            "treating the role as unfilled", agent_name, role_id, exc_info=True,
        )
        return None
    return _emails_from(answer, "people_for_role_id", agent_name, role_id)


#: What :func:`resolve_role_holder` may answer besides ``None``.
ROLE_HOLDER_SELF = "self"
ROLE_HOLDER_AGENT = "agent"


def resolve_role_holder(agent_name: str, role_id: str) -> Optional[str]:
    """Whether an agent is on record as the holder of canon role ``role_id``,
    as ``agent_name`` may be told it: :data:`ROLE_HOLDER_SELF` (it holds the
    seat itself), :data:`ROLE_HOLDER_AGENT` (another agent does), or ``None``.

    ``None`` for every degraded case too (no provider, no ``role_holder_for``,
    an answer of ``None``, a raise, a malformed shape or an unknown value), so
    a caller words its refusal as if no agent held the seat. It carries no
    agent's name, and it is never an authorization input: a held seat fills no
    role (see the Protocol note).
    """
    provider = _provider
    fn = getattr(provider, "role_holder_for", None) if provider is not None else None
    if fn is None:
        return None
    try:
        answer = fn(agent_name, role_id)
    except Exception:  # noqa: BLE001 — a provider bug must never break a refusal
        logger.warning(
            "[assignment_provider] provider.role_holder_for failed for %s/%s; "
            "wording the refusal without it", agent_name, role_id, exc_info=True,
        )
        return None
    holder = answer.get("holder") if isinstance(answer, Mapping) else None
    return holder if holder in (ROLE_HOLDER_SELF, ROLE_HOLDER_AGENT) else None


def resolve_role_holder_agent(agent_name: str, role_id: str) -> Optional[str]:
    """The agent that holds canon role ``role_id``, for delivery only
    (trinity-enterprise#1853), or ``None``: no holder, and every degraded case.

    BACKEND ONLY. The answer is not limited to agents ``agent_name`` may know
    about, so the caller checks permission before anything depends on it and
    never returns the name (`role_delivery_service.find_holder`). It is not a
    person and decides nothing (see the Protocol note).
    """
    provider = _provider
    fn = getattr(provider, "role_holder_agent_for", None) if provider is not None else None
    if fn is None:
        return None
    try:
        answer = fn(agent_name, role_id)
    except Exception:  # noqa: BLE001 — a provider bug reads as "nobody holds it"
        logger.warning(
            "[assignment_provider] provider.role_holder_agent_for failed for %s/%s",
            agent_name, role_id, exc_info=True,
        )
        return None
    holder = answer.get("agent") if isinstance(answer, Mapping) else None
    return holder if isinstance(holder, str) and holder else None


def resolve_approver_roles(agent_name: str) -> Optional[List[Dict[str, Optional[str]]]]:
    """The canon role ids ``agent_name``'s roster names, as
    ``[{"id", "title"}]``, or ``None`` when no provider answers
    (trinity-enterprise#848).

    ``None`` — no provider, no ``approver_roles_for``, an answer of ``None``, a
    raise, or a malformed shape — means role ids are not available on this
    install right now; the gate map then offers kinds only and refuses a
    ``role:<id>`` as `approver_unavailable`. ``[]`` is a real empty roster.
    Ids are lower-cased (the stored form) and de-duplicated in order; an id
    that fails :data:`ROLE_ID_RE` is dropped with a warning (it could never be
    stored on a gate); the list is capped at :data:`MAX_APPROVER_ROLES`.
    """
    provider = _provider
    fn = getattr(provider, "approver_roles_for", None) if provider is not None else None
    if fn is None:
        return None
    try:
        answer = fn(agent_name)
    except Exception:  # noqa: BLE001 — a provider bug must never break the map read
        logger.warning(
            "[assignment_provider] provider.approver_roles_for failed for %s; "
            "offering kinds only", agent_name, exc_info=True,
        )
        return None
    if answer is None:
        return None
    roles = answer.get("roles") if isinstance(answer, Mapping) else None
    if not isinstance(roles, (list, tuple)) or not all(
            isinstance(r, Mapping) and isinstance(r.get("id"), str)
            and (r.get("title") is None or isinstance(r.get("title"), str)) for r in roles):
        logger.warning(
            "[assignment_provider] provider.approver_roles_for returned a malformed "
            "answer for %s (expected {'roles': [{'id', 'title'?}, ...]}); offering kinds only",
            agent_name,
        )
        return None
    out: List[Dict[str, Optional[str]]] = []
    seen: Dict[str, int] = {}
    for entry in roles:
        raw = entry["id"]
        if not ROLE_ID_RE.fullmatch(raw):
            logger.warning(
                "[assignment_provider] provider.approver_roles_for returned the role id %r "
                "for %s, which is not a valid role id; dropped", raw[:80], agent_name,
            )
            continue
        role_id = raw.lower()
        title = entry.get("title") or None
        if role_id in seen:
            if title and not out[seen[role_id]]["title"]:
                out[seen[role_id]]["title"] = title
            continue
        if len(out) >= MAX_APPROVER_ROLES:
            break
        seen[role_id] = len(out)
        out.append({"id": role_id, "title": title})
    return out


def resolve_assignment(
    agent_name: Optional[str], triggered_by: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Resolve the assignment facts to render for ``agent_name``, or ``None``.

    ``None`` covers every degraded case identically — no provider, no
    assignment, a provider error, a malformed answer — because the renderer's
    contract is already "omit any field that is None or empty". There is no
    caller that could act on the difference.
    """
    if not agent_name:
        return None
    provider = _provider
    if provider is None:
        return None  # core build — no assignment record
    try:
        answer = provider.assignment_for(agent_name, triggered_by)
    except Exception:  # noqa: BLE001 — never let a provider bug break every prompt
        logger.warning(
            "[assignment_provider] provider.assignment_for failed for %s; "
            "rendering without assignment",
            agent_name,
            exc_info=True,
        )
        return None
    return _validated(answer, agent_name)


#: The answer :func:`resolve_seat` gives when nothing better is known.
SEAT_CASES = ("holds", "serves", "none")


def _no_seat(reason: str) -> Dict[str, Any]:
    return {"case": "none", "role_id": None, "seats": [], "reason": reason}


def resolve_seat(agent_name: Optional[str]) -> Dict[str, Any]:
    """Which seat ``agent_name`` holds or serves (trinity-enterprise#811).

    Always a dict, never ``None`` and never a raise: the callers (the readiness
    gate above all) must treat ambiguity as "no seat", and a caller that had to
    tell ``None`` from a dict would be one more place to get that wrong.

    ``{"case", "role_id", "seats", "reason"}``. ``reason`` is ``"provider"`` when
    a registered provider answered, else why the answer is "no seat":
    ``no_agent`` / ``no_provider`` / ``unsupported`` (a provider without
    ``seat_for``) / ``no_answer`` / ``error`` / ``malformed``.
    """
    if not agent_name:
        return _no_seat("no_agent")
    provider = _provider
    if provider is None:
        return _no_seat("no_provider")
    seat_for = getattr(provider, "seat_for", None)
    if seat_for is None:
        return _no_seat("unsupported")
    try:
        answer = seat_for(agent_name)
    except Exception:  # noqa: BLE001 — a provider bug must never break a gate
        logger.warning("[assignment_provider] provider.seat_for failed for %s; "
                       "answering no seat", agent_name, exc_info=True)
        return _no_seat("error")
    if answer is None:
        return _no_seat("no_answer")
    if not isinstance(answer, Mapping):
        return _no_seat("malformed")
    case = answer.get("case")
    role_id = answer.get("role_id")
    seats = answer.get("seats")
    if (case not in SEAT_CASES
            or (role_id is not None and not isinstance(role_id, str))
            or (case != "none" and not role_id)
            or not isinstance(seats, (list, tuple))
            or not all(isinstance(v, str) for v in seats)):
        logger.warning("[assignment_provider] provider.seat_for returned a malformed "
                       "answer for %s; answering no seat", agent_name)
        return _no_seat("malformed")
    if case == "none":
        role_id = None
    return {"case": case, "role_id": role_id, "seats": list(seats), "reason": "provider"}


#: Where a served seat came from (trinity-enterprise#814).
SERVED_SOURCES = ("holds", "person", "primary", "none")


def resolve_served_seat(agent_name: Optional[str], person_email: Optional[str]) -> Dict[str, Any]:
    """The seat a run addressed to ``person_email`` serves (trinity-enterprise#814).

    Always ``{"role_id", "source"}``, never a raise. The person's own
    assignment row decides; the agent's own seat (``holds``) wins over it, and
    the primary's seat is the fallback — which is also the whole answer when
    no person is known or the provider predates ``served_seat_for``.
    """
    def _fallback() -> Dict[str, Any]:
        seat = resolve_seat(agent_name)
        if seat["case"] == "holds":
            return {"role_id": seat["role_id"], "source": "holds"}
        if seat["case"] == "serves":
            return {"role_id": seat["role_id"], "source": "primary"}
        return {"role_id": None, "source": "none"}

    email = (person_email or "").strip().lower()
    provider = _provider
    fn = getattr(provider, "served_seat_for", None) if provider is not None else None
    if not agent_name or not email or fn is None:
        return _fallback()
    try:
        answer = fn(agent_name, email)
    except Exception:  # noqa: BLE001 — a provider bug must never break a turn
        logger.warning("[assignment_provider] provider.served_seat_for failed for %s; "
                       "falling back to the primary's seat", agent_name, exc_info=True)
        return _fallback()
    if answer is None:
        return _fallback()
    if (not isinstance(answer, Mapping)
            or answer.get("source") not in SERVED_SOURCES
            or (answer.get("role_id") is not None and not isinstance(answer.get("role_id"), str))
            or (answer.get("source") != "none" and not answer.get("role_id"))):
        logger.warning("[assignment_provider] provider.served_seat_for returned a malformed "
                       "answer for %s; falling back to the primary's seat", agent_name)
        return _fallback()
    source = answer["source"]
    return {"role_id": answer.get("role_id") if source != "none" else None, "source": source}


# --- trinity-enterprise#1030: seats a system manifest declares --------------

def seat_writer_installed() -> bool:
    """Can ``seat:`` be both read and written on this install? Only when a
    provider answers ``seat_for`` AND ``set_seat``; otherwise the class is
    unobserved — never "in sync", never a blocker."""
    provider = _provider
    return (provider is not None and getattr(provider, "seat_for", None) is not None
            and getattr(provider, "set_seat", None) is not None)


def person_seat_reader_installed() -> bool:
    """Can ``person_seats:`` be observed on this install?"""
    provider = _provider
    return provider is not None and getattr(provider, "person_seat_status", None) is not None


class SeatWriterUnavailable(RuntimeError):
    """``set_seat`` was called on an install without the hook."""


def write_seat(agent_name: str, role_id: str, created_by: Optional[str]) -> Dict[str, Any]:
    """Seat ``agent_name`` in ``role_id`` through the provider's ``set_seat``.

    ``{"changed": bool}`` or ``{"refused": code}``. The caller has already
    judged the principal; ``created_by`` is attribution only. Raises
    :class:`SeatWriterUnavailable` without the hook (callers check
    :func:`seat_writer_installed` first) and ``ValueError`` on a malformed
    answer; a provider raise propagates — a write's failure is the caller's
    to record, never swallowed here."""
    provider = _provider
    fn = getattr(provider, "set_seat", None) if provider is not None else None
    if fn is None:
        raise SeatWriterUnavailable("no seat writer is installed")
    answer = fn(agent_name, role_id, created_by)
    if not isinstance(answer, Mapping):
        raise ValueError("the seat writer returned a malformed answer")
    refused = answer.get("refused")
    if refused is not None:
        code = refused if isinstance(refused, str) and ROLE_ID_RE.fullmatch(refused) else "refused"
        return {"refused": code}
    return {"changed": bool(answer.get("changed"))}


def resolve_person_seat(agent_name: str, role_id: str, kind: str) -> str:
    """``filled`` / ``vacant`` / ``unobserved`` (no hook, or the hook answers
    ``None``) / ``error`` (a raise or a malformed answer — a READ failure,
    which a caller must not read as unobserved). Never a person."""
    provider = _provider
    fn = getattr(provider, "person_seat_status", None) if provider is not None else None
    if fn is None:
        return "unobserved"
    try:
        answer = fn(agent_name, role_id, kind)
    except Exception:  # noqa: BLE001 — answered as a read failure, never a raise
        logger.warning("[assignment_provider] provider.person_seat_status failed for %s/%s",
                       agent_name, role_id, exc_info=True)
        return "error"
    if answer is None:
        return "unobserved"
    if not isinstance(answer, Mapping) or not isinstance(answer.get("filled"), bool):
        logger.warning("[assignment_provider] provider.person_seat_status returned a "
                       "malformed answer for %s/%s", agent_name, role_id)
        return "error"
    return "filled" if answer["filled"] else "vacant"


# --- trinity-enterprise#1174: the hub member's seat -------------------------

#: What :func:`resolve_member_seat` may answer from a provider.
MEMBER_SEAT_STATES = ("filled", "partial", "vacant", "differs", "no_member",
                      "entitlement_missing")
#: The provider's own name for what is missing rides on this state as
#: ``entitlement_missing:<name>`` — OSS names no module's entitlement.
ENTITLEMENT_MISSING = "entitlement_missing"


def member_seat_writer_installed() -> bool:
    """Can a ``holder: member`` seat be both read and written on this install?"""
    provider = _provider
    return (provider is not None
            and getattr(provider, "member_seat_status", None) is not None
            and getattr(provider, "seat_member", None) is not None)


def resolve_member_seat(agent_name: str, role_id: str, kind: str) -> str:
    """One of :data:`MEMBER_SEAT_STATES`, ``unobserved`` (no hook, or the hook
    answers ``None``) or ``error`` (a raise or a malformed answer — a READ
    failure, never unobserved). ``entitlement_missing`` carries the provider's
    ``entitlement`` as ``entitlement_missing:<name>`` when it is id-shaped.
    Never a person."""
    provider = _provider
    fn = getattr(provider, "member_seat_status", None) if provider is not None else None
    if fn is None:
        return "unobserved"
    try:
        answer = fn(agent_name, role_id, kind)
    except Exception:  # noqa: BLE001 — answered as a read failure, never a raise
        logger.warning("[assignment_provider] provider.member_seat_status failed for %s",
                       agent_name, exc_info=True)
        return "error"
    if answer is None:
        return "unobserved"
    if not isinstance(answer, Mapping) or answer.get("state") not in MEMBER_SEAT_STATES:
        logger.warning("[assignment_provider] provider.member_seat_status returned a "
                       "malformed answer for %s", agent_name)
        return "error"
    entitlement = answer.get("entitlement")
    if (answer["state"] == ENTITLEMENT_MISSING and isinstance(entitlement, str)
            and ROLE_ID_RE.fullmatch(entitlement)):
        return f"{ENTITLEMENT_MISSING}:{entitlement}"
    return answer["state"]


def write_member_seat(agent_name: str, role_id: str, kind: str,
                      created_by: Optional[str]) -> Dict[str, Any]:
    """Seat the recorded member through ``seat_member``.

    ``{"changed": bool, "shared": bool}`` or ``{"refused": code}`` — nothing
    else crosses back, so no address reaches the apply report. Raises
    :class:`SeatWriterUnavailable` without the hook and ``ValueError`` on a
    malformed answer; a provider raise propagates (the caller records it)."""
    provider = _provider
    fn = getattr(provider, "seat_member", None) if provider is not None else None
    if fn is None:
        raise SeatWriterUnavailable("no member seat writer is installed")
    answer = fn(agent_name, role_id, kind, created_by)
    if not isinstance(answer, Mapping):
        raise ValueError("the member seat writer returned a malformed answer")
    refused = answer.get("refused")
    if refused is not None:
        code = refused if isinstance(refused, str) and ROLE_ID_RE.fullmatch(refused) else "refused"
        return {"refused": code}
    return {"changed": bool(answer.get("changed")), "shared": bool(answer.get("shared"))}
