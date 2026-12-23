"""ent#467 — `/ws` may not broadcast one tenant's agents to another.

`/ws` was `SCOPE_ALL` and unfiltered: every `agent_activity`, `agent_created`,
`operator_queue_*` and `agent_shared` event reached EVERY authenticated
client. Any `role=user` with a single shared agent could mint a `/ws` ticket
(`POST /api/ws/ticket` is plain `get_current_user`) and read the whole
instance's agent names, execution ids and activity types — and, from the two
sharing events, another user's email address. `/ws/events` had scoped by
`accessible_agents` since #306; `/ws` never did.

What is pinned here:

  * the visibility rule itself — a `/ws` client sees an event only when EVERY
    agent the payload names is one it may access, admins short-circuit before
    the roster is consulted, and an event naming no agent stays fleet-visible;
  * that BOTH delivery paths filter. Live fan-out is the obvious one; the
    reconnect replay (`_catchup`) re-reads history straight out of Redis, so a
    filter wired only into `_fanout` would hand the entire unfiltered backlog
    to any client that reconnects with `last-event-id`;
  * `SCOPE_SCOPED` (`/ws/events`) semantics are UNCHANGED — a security fix to
    one surface must not quietly move what the other one delivers;
  * identity resolution fails CLOSED — an unknown, suspended, or email-less
    subject closes the socket instead of registering an unscoped client;
  * and the **discovery guard**: every `/ws` broadcast payload in the tree is
    either agent-keyed (the extractor finds its agent) or explicitly listed as
    fleet-level with a reason. The extractor reads a fixed key vocabulary, so
    a new event shape that stores its agent under a novel key would be
    fleet-visible again — silently. The guard, not the extractor, is what
    stops that, which is why it is written over every call site rather than
    over the ones this issue named.
"""
from __future__ import annotations

import ast
import asyncio
import functools
import json
import re
from pathlib import Path

import pytest

from services import event_bus as event_bus_mod
from services.event_bus import (
    SCOPE_ALL,
    SCOPE_SCOPED,
    StreamDispatcher,
    agent_names_in_payload,
)
from services.ws_identity_service import resolve_ws_identity

_ClientSlot = event_bus_mod._ClientSlot
_PAYLOAD_AGENT_KEYS = event_bus_mod._PAYLOAD_AGENT_KEYS
_DATA_AGENT_KEYS = event_bus_mod._DATA_AGENT_KEYS
_DETAILS_AGENT_KEYS = event_bus_mod._DETAILS_AGENT_KEYS
_event_is_visible = event_bus_mod._event_is_visible

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"

pytestmark = pytest.mark.unit


def _slot(scope=SCOPE_ALL, *, is_admin=False, agents=(), email="user@example.com"):
    async def _send(_payload):  # pragma: no cover — never awaited in these tests
        return None

    return _ClientSlot(
        ws=object(),
        scope=scope,
        send_func=_send,
        is_admin=is_admin,
        accessible_agents=set(agents),
        email=email,
    )


# ---------------------------------------------------------------------------
# Which agents does a payload name?
# ---------------------------------------------------------------------------

# Verbatim shapes of the live `/ws` broadcasts, one per distinct payload
# layout. They disagree about where the agent name lives, which is the whole
# reason identity is derived in one place instead of at each call site.
LIVE_PAYLOADS = {
    "agent_activity": ({"type": "agent_activity", "agent_name": "alpha", "details": {}}, {"alpha"}),
    "agent_created": ({"event": "agent_created", "data": {"name": "alpha", "port": 2222}}, {"alpha"}),
    "agent_deleted": ({"event": "agent_deleted", "data": {"name": "alpha"}}, {"alpha"}),
    "agent_started": (
        {"event": "agent_started", "type": "agent_started", "name": "alpha",
         "data": {"name": "alpha", "credentials_injection": "ok"}},
        {"alpha"},
    ),
    "agent_renamed": (
        {"event": "agent_renamed", "type": "agent_renamed", "name": "beta",
         "data": {"old_name": "alpha", "new_name": "beta"}},
        {"alpha", "beta"},
    ),
    "agent_shared": (
        {"event": "agent_shared", "data": {"name": "alpha", "shared_with": "other@example.com"}},
        {"alpha"},
    ),
    "operator_queue_new": (
        {"type": "operator_queue_new", "data": {"id": "q1", "agent_name": "alpha"}},
        {"alpha"},
    ),
    "agent_collaboration": (
        {"type": "agent_collaboration", "source_agent": "alpha", "target_agent": "beta"},
        {"alpha", "beta"},
    ),
    "agent_tags_changed": ({"type": "agent_tags_changed", "agent_name": "alpha"}, {"alpha"}),
    "chat_response_ready": (
        {"type": "chat_response_ready", "execution_id": "e1", "agent_name": "alpha"},
        {"alpha"},
    ),
    "notifications_cleared_all": (
        {"type": "notifications_cleared", "data": {"count": 3, "agent_name": None}},
        set(),
    ),
    "resync_required": ({"type": "resync_required", "reason": "trimmed"}, set()),
}


@pytest.mark.parametrize("label", sorted(LIVE_PAYLOADS))
def test_agent_names_are_derived_from_the_live_payload_shapes(label):
    payload, expected = LIVE_PAYLOADS[label]
    assert agent_names_in_payload(payload) == expected


def test_details_is_read_narrowly():
    """`details` is free-form: an activity's `details["name"]` can hold a TOOL
    name. Reading it as an agent would hide the event from the agent's own
    owner — over-filtering is how this change breaks a working UI, so only the
    two collaboration keys are read there."""
    payload = {"type": "agent_activity", "agent_name": "alpha",
               "details": {"name": "Bash", "tool_name": "Bash"}}
    assert agent_names_in_payload(payload) == {"alpha"}
    collab = {"type": "agent_activity", "agent_name": "alpha",
              "details": {"source_agent": "alpha", "target_agent": "beta"}}
    assert agent_names_in_payload(collab) == {"alpha", "beta"}


def test_non_dict_and_blank_values_are_not_agents():
    assert agent_names_in_payload(None) == frozenset()
    assert agent_names_in_payload("nope") == frozenset()
    assert agent_names_in_payload({"agent_name": "", "data": {"name": "   "}}) == frozenset()
    assert agent_names_in_payload({"agent_name": 17, "data": None}) == frozenset()


# ---------------------------------------------------------------------------
# The visibility rule
# ---------------------------------------------------------------------------

def test_ws_client_does_not_see_an_agent_it_cannot_access():
    """The reported disclosure, stated as a test."""
    slot = _slot(agents={"mine"})
    foreign = frozenset({"someone-elses-agent"})
    assert _event_is_visible(slot, SCOPE_ALL, None, foreign) is False


def test_ws_client_still_sees_its_own_agents():
    slot = _slot(agents={"mine"})
    assert _event_is_visible(slot, SCOPE_ALL, None, frozenset({"mine"})) is True


def test_an_event_naming_no_agent_stays_fleet_visible():
    """Fail-open by design — `resync_required` and a fleet-wide
    `notifications_cleared` name nobody. The discovery guard below is what
    keeps this from becoming a silent hole."""
    slot = _slot(agents=set())
    assert _event_is_visible(slot, SCOPE_ALL, None, frozenset()) is True
    assert _event_is_visible(slot, SCOPE_ALL, None, None) is True


def test_a_multi_agent_event_needs_every_agent_accessible():
    """A collaboration between an agent you own and one you cannot see is
    withheld: the value being protected is the other agent's existence."""
    slot = _slot(agents={"mine"})
    assert _event_is_visible(slot, SCOPE_ALL, None, frozenset({"mine", "theirs"})) is False


def test_admins_are_never_filtered_and_never_need_a_roster():
    """An admin's roster would be a connect-time snapshot; filtering on it
    would blind the operator to every agent created after the page loaded."""
    slot = _slot(is_admin=True, agents=set())
    assert _event_is_visible(slot, SCOPE_ALL, None, frozenset({"anything"})) is True


def test_scoped_surface_semantics_are_unchanged():
    """`/ws/events` (#306) keeps keying on the single envelope `agent_name`
    `publish()` infers — this fix must not move what that surface delivers."""
    scoped = _slot(SCOPE_SCOPED, agents={"a"})
    assert _event_is_visible(scoped, SCOPE_SCOPED, "a", None) is True
    assert _event_is_visible(scoped, SCOPE_SCOPED, "b", None) is False
    assert _event_is_visible(scoped, SCOPE_SCOPED, None, None) is False
    assert _event_is_visible(scoped, SCOPE_ALL, "a", frozenset({"a"})) is False
    admin_scoped = _slot(SCOPE_SCOPED, is_admin=True)
    assert _event_is_visible(admin_scoped, SCOPE_SCOPED, "anything", None) is True


# ---------------------------------------------------------------------------
# Both delivery paths, not just the obvious one
# ---------------------------------------------------------------------------

def _fields(payload: dict, scope: str = SCOPE_ALL) -> dict:
    return {"payload": json.dumps(payload), "scope": scope, "agent_name": ""}


@pytest.mark.asyncio
async def test_live_fanout_withholds_a_foreign_agents_activity():
    dispatcher = StreamDispatcher()
    mine, theirs = _slot(agents={"mine"}), _slot(agents={"theirs"}, email="b@example.com")
    dispatcher._clients = {"a": mine, "b": theirs}

    await dispatcher._fanout("1-1", _fields(
        {"type": "agent_activity", "agent_name": "mine", "details": {"execution_id": "e1"}}
    ))

    assert mine.queue.qsize() == 1
    assert theirs.queue.qsize() == 0


@pytest.mark.asyncio
async def test_reconnect_replay_applies_the_same_filter(monkeypatch):
    """A `/ws` reconnect passes `last-event-id` and the dispatcher re-reads
    history from Redis. A filter wired only into `_fanout` would hand the
    whole unfiltered backlog to the client that asked for it."""
    dispatcher = StreamDispatcher()
    slot = _slot(agents={"mine"})

    class _FakeRedis:
        async def xrange(self, _key, min=None, max=None, count=None):  # noqa: A002
            if min == "-":
                # Oldest surviving id — below the client's cursor, so the
                # dispatcher's trim-race check passes and we exercise replay
                # itself rather than the resync path.
                return [("0-1", _fields({"type": "agent_activity", "agent_name": "mine"}))]
            return [
                ("1-1", _fields({"type": "agent_activity", "agent_name": "mine"})),
                ("1-2", _fields({"type": "agent_activity", "agent_name": "theirs"})),
            ]

    async def _fake_get_redis():
        return _FakeRedis()

    monkeypatch.setattr(dispatcher, "_get_redis", _fake_get_redis)
    await dispatcher._catchup("c", slot, "1-0", "1-9")

    delivered = [slot.queue.get_nowait()[1] for _ in range(slot.queue.qsize())]
    assert [d.get("agent_name") for d in delivered] == ["mine"]


def test_both_delivery_paths_pass_the_derived_set():
    """A path that forgets the argument silently reverts to fleet-visible —
    the pre-fix behaviour — so the wiring is pinned structurally rather than
    left to whoever edits the dispatcher next."""
    tree = ast.parse((_BACKEND / "services" / "event_bus.py").read_text())
    for fn_name in ("_fanout", "_catchup"):
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name
        )
        calls = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "_event_is_visible"
        ]
        assert calls, f"{fn_name} no longer consults _event_is_visible"
        for call in calls:
            assert len(call.args) >= 4, (
                f"{fn_name} calls _event_is_visible without the derived agent set — "
                "the SCOPE_ALL filter is inert on that path"
            )


# ---------------------------------------------------------------------------
# A share granted mid-connection has to reach a live socket
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_access_changing_event_refreshes_a_live_roster():
    dispatcher = StreamDispatcher()
    slot = _slot(agents=set())
    dispatcher._clients = {"a": slot}
    dispatcher.set_accessible_resolver(lambda email: ["newly-shared"])

    await dispatcher._fanout("1-1", _fields(
        {"event": "agent_shared", "data": {"name": "newly-shared", "shared_with": "user@example.com"}}
    ))
    await asyncio.gather(*list(dispatcher._refresh_tasks))

    assert slot.accessible_agents == {"newly-shared"}


@pytest.mark.asyncio
async def test_the_refresh_is_deduped_per_user_not_per_socket():
    """Several browser tabs are several slots with one roster. Per-slot
    refreshing would fire one DB read per tab into a ~32-thread pool on every
    agent-create."""
    calls = []
    dispatcher = StreamDispatcher()
    tabs = [_slot(agents=set(), email="same@example.com") for _ in range(3)]
    other = _slot(agents=set(), email="other@example.com")
    dispatcher._clients = {str(i): s for i, s in enumerate(tabs + [other])}

    def _resolver(email):
        calls.append(email)
        return ["shared-with-both"]

    dispatcher.set_accessible_resolver(_resolver)
    await dispatcher._fanout("1-1", _fields({"event": "agent_created", "data": {"name": "x"}}))
    await asyncio.gather(*list(dispatcher._refresh_tasks))

    assert sorted(calls) == ["other@example.com", "same@example.com"]
    for slot in tabs + [other]:
        assert slot.accessible_agents == {"shared-with-both"}


@pytest.mark.asyncio
async def test_an_ordinary_event_does_not_hit_the_database():
    calls = []
    dispatcher = StreamDispatcher()
    dispatcher._clients = {"a": _slot(agents={"mine"})}
    dispatcher.set_accessible_resolver(lambda email: calls.append(email) or [])

    await dispatcher._fanout("1-1", _fields({"type": "agent_activity", "agent_name": "mine"}))
    await asyncio.sleep(0)

    assert calls == [], "roster refresh must be event-triggered, never per-event polling"


@pytest.mark.asyncio
async def test_a_failing_resolver_leaves_the_previous_roster_in_place():
    """A failed read keeps the previous roster until the next read replaces
    it; emptying it would break a working UI."""
    dispatcher = StreamDispatcher()
    slot = _slot(agents={"mine"})
    dispatcher._clients = {"a": slot}

    def _boom(_email):
        raise RuntimeError("db down")

    dispatcher.set_accessible_resolver(_boom)
    await dispatcher._fanout("1-1", _fields({"event": "agent_created", "data": {"name": "x"}}))
    await asyncio.gather(*list(dispatcher._refresh_tasks))

    assert slot.accessible_agents == {"mine"}
    assert slot.refreshing is False


# ---------------------------------------------------------------------------
# Identity resolution fails closed
# ---------------------------------------------------------------------------

class _FakeDb:
    def __init__(self, user=None, agents=None, raises=False):
        self._user, self._agents, self._raises = user, agents or [], raises

    def get_user_by_username(self, _username):
        if self._raises:
            raise RuntimeError("db down")
        return self._user

    def get_accessible_agent_names(self, _email, _is_admin):
        return self._agents


@pytest.fixture
def fake_db(monkeypatch):
    import database

    def _install(**kwargs):
        monkeypatch.setattr(database, "db", _FakeDb(**kwargs))

    return _install


@pytest.mark.parametrize("kwargs", [
    {"user": None},                                                    # unknown subject
    {"user": {"role": "user", "email": "u@e.com", "suspended_at": "2026-01-01T00:00:00Z"}},
    {"raises": True},                                                  # DB unreachable
])
def test_unresolvable_identities_close_the_socket(fake_db, kwargs):
    fake_db(**kwargs)
    assert resolve_ws_identity("someone") is None


def test_a_non_admin_without_an_email_is_resolved_with_an_empty_roster(fake_db):
    """Not a refusal: `agent_ownership` joins `users.email` and `agent_sharing`
    is keyed on it, so this user can access no agent. The empty set is the
    exact answer, and the frontend never retries a 4001 — refusing would leave
    a legacy row permanently dark instead of merely agent-less."""
    # `operator`: any non-admin rung with no kind filter. The Workspace-only
    # `user` is covered in test_837_ws_workspace_event_kinds.py.
    fake_db(user={"role": "operator", "email": ""}, agents=["should-not-be-read"])
    assert resolve_ws_identity("someone") == {
        "email": "", "is_admin": False, "accessible_agents": [],
        "allowed_types": None, "allowed_fields": None,
    }


def test_a_non_admin_gets_only_its_accessible_agents(fake_db):
    fake_db(user={"role": "operator", "email": "u@e.com"}, agents=["mine"])
    identity = resolve_ws_identity("someone")
    assert identity == {"email": "u@e.com", "is_admin": False, "accessible_agents": ["mine"],
                        "allowed_types": None, "allowed_fields": None}


def test_an_admin_is_flagged_and_carries_no_roster(fake_db):
    fake_db(user={"role": "admin", "email": "a@e.com"}, agents=["everything"])
    identity = resolve_ws_identity("admin")
    assert identity["is_admin"] is True
    assert identity["accessible_agents"] == []


def test_the_ws_endpoint_refuses_an_unresolvable_subject():
    """The endpoint must CLOSE, not accept-then-register-empty: a socket that
    connects and silently receives nothing is the failure nobody reports."""
    source = (_BACKEND / "main.py").read_text()
    start = source.index('@app.websocket("/ws")')
    body = source[start:source.index('@app.websocket("/ws/events")')]
    assert "resolve_ws_identity" in body
    assert "if identity is None:" in body
    close_at = body.index("if identity is None:")
    connect_at = body.index("await manager.connect(")
    assert close_at < connect_at, "identity is resolved after the socket is registered"


def test_connect_defaults_are_fail_closed():
    """A caller that forgets the identity arguments registers a client that
    sees only agent-less events, never the whole fleet."""
    source = (_BACKEND / "main.py").read_text()
    tree = ast.parse(source)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "connect"
    )
    assert [a.arg for a in fn.args.kwonlyargs] == [
        "email", "is_admin", "accessible_agents", "allowed_types", "allowed_fields",
    ]
    # `allowed_types` / `allowed_fields` (#837): the empty set — nothing usable.
    assert [ast.unparse(d) for d in fn.args.kw_defaults] == [
        "''", "False", "None", "frozenset()", "frozenset()",
    ]


# ---------------------------------------------------------------------------
# Discovery guard — every `/ws` payload is classified
# ---------------------------------------------------------------------------

# Payloads the extractor cannot key, each with the reason it is fleet-visible.
# An entry here is a decision, not an exemption to be copied: adding one means
# asserting that the event names no agent a stranger should not learn about,
# and that it carries nothing about a PERSON (see `PERSON_KEY`).
FLEET_LEVEL_ALLOWLIST = {
    # A bulk "clear resolved"/"dismiss all" reports a count for the acting
    # operator's own accessible set; it names no agent.
    ("routers/operator_queue.py", "operator_queue_cleared"),
    # trinity-enterprise#611: the ask sink's bulk-cancel trigger — ONE per sweep,
    # and a sweep can span agents, so it names none; it carries only the count
    # (the acting operator's email is on neither copy — the router's dropped it
    # in trinity-enterprise#715). Listeners refetch the access-controlled list,
    # the same footing as the entry above.
    ("services/ask_service.py", "operator_queue_cleared"),
    # #2915: ONE thin trigger per poll cycle when any row's sync or delivery
    # state changed. Carries NO payload (#918); listeners refetch
    # GET /api/operator-queue, which scopes rows to the caller's accessible
    # agents — the same footing as `operator_queue_cleared` above.
    ("services/operator_queue_service/poller.py", "operator_queue_sync"),
    # ent#170 room triggers are ids only (`room_id` + `seq`). `identity` on
    # `room_participant_state` IS an agent name, but the column is polymorphic
    # (agent name / user id / client email), so keying on it would drop the
    # event for the room's own human participants. Scoping room events by room
    # membership is tracked separately — see the debt inbox entry for ent#467.
    ("shared_sessions/service.py", "<dynamic>"),
    # trinity-enterprise#1341: `agent_name` is OPTIONAL here
    # (`DismissAllRequest.agent_name: Optional[str] = None`). A clear for one
    # agent is keyed; a fleet-wide clear carries `agent_name: None` and reaches
    # every operator client. So this site is fleet-level, and the payload is a
    # count and nothing else (#3392 dropped the clearer's identity). Listeners
    # refetch the access-controlled list.
    ("routers/notifications.py", "notifications_cleared"),
}

# Sites whose agent key the guard cannot PROVE is always a name (it reads a row
# or a local rather than a `str` parameter or a required model field), each
# with why it is. Reviewed, not exempt: the value named must be unable to be
# empty. A site whose key is provably optional cannot be listed here — it is
# fleet-level and belongs in FLEET_LEVEL_ALLOWLIST.
KEYED_BY_REVIEW = {
    # The row just written or read: `operator_queue.agent_name` is NOT NULL.
    ("services/ask_service.py", "operator_queue_responded"): "updated['agent_name'], an operator_queue row",
    ("services/ask_service.py", "operator_queue_cancelled"): (
        "operator_queue rows (`updated`, `pred`), a `str` parameter, or a name taken from those rows"),
    ("services/ask_service.py", "operator_queue_new"): "an operator_queue row, or a `str` parameter",
    # `agent_loops.agent_name` is NOT NULL.
    ("services/loop_service.py", "loop_run_completed"): "loop['agent_name'], an agent_loops row",
    ("services/loop_service.py", "loop_completed"): "loop['agent_name'], an agent_loops row",
    # `agent_reports.agent_name` is NOT NULL; the row was just inserted.
    ("services/report_service.py", "agent_report"): "report['agent_name'], an agent_reports row",
}

# A key that says who a PERSON is. No fleet-level payload may carry one: that
# is the half of the leak the scope filter cannot help with (#3392, ent#715).
PERSON_KEY = re.compile(r"(^|_)(email|user|username|user_id|by|actor|owner|person|operator)($|_)")


def _dict_keys(node: ast.Dict):
    return [
        (k.value, v)
        for k, v in zip(node.keys, node.values)
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    ]


def _resolve_payload(node, assigns, depth=0):
    """Follow `broadcast(json.dumps(event))` back to the dict literal."""
    if depth > 4 or node is None:
        return None
    if isinstance(node, ast.Dict):
        return node
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "dumps":
        return _resolve_payload(node.args[0] if node.args else None, assigns, depth + 1)
    # `event = thin_event({...})` (trinity-enterprise#1856): the dict is the argument.
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "thin_event":
        return _resolve_payload(node.args[0] if node.args else None, assigns, depth + 1)
    if isinstance(node, ast.Name):
        return _resolve_payload(assigns.get(node.id), assigns, depth + 1)
    return None


# --- how sure is the guard that an agent key holds a name? ------------------
#
# The first version of this guard filled every key with "x" and asked the
# extractor. That reads `"agent_name": body.agent_name` as keyed, when the
# field is `Optional[str] = None` and the event goes out with `None` on a
# fleet-wide clear (trinity-enterprise#1341). A key's PRESENCE says nothing;
# what matters is whether its value can be empty.
#
#   required  a non-empty string literal, a parameter annotated without
#             `Optional`/`None` and without a `None` default, or a field the
#             request/row model declares non-optional
#   optional  a parameter or model field that admits `None`
#   unknown   anything else (a row subscript, a local, an unresolved type)

def _admits_none(annotation) -> bool:
    if annotation is None:
        return False
    text = ast.unparse(annotation)
    return "Optional" in text or "None" in text


def _model_fields() -> dict:
    """`{class name: {field: 'required' | 'optional'}}` for the model modules."""
    out = {}
    for module in ("models.py", "db_models.py"):
        tree = ast.parse((_BACKEND / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            fields = {}
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    none_default = isinstance(stmt.value, ast.Constant) and stmt.value.value is None
                    fields[stmt.target.id] = (
                        "optional" if none_default or _admits_none(stmt.annotation) else "required")
            out[node.name] = fields
    return out


def _parameters(function) -> dict:
    """`{name: (annotation, has a None default)}`; empty for module scope."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return {}
    args = function.args
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    pairs = list(zip(positional, defaults)) + list(zip(args.kwonlyargs, args.kw_defaults))
    return {
        p.arg: (p.annotation, isinstance(d, ast.Constant) and d.value is None)
        for p, d in pairs
    }


def _certainty(value, function, models) -> str:
    params = _parameters(function)
    if isinstance(value, ast.Constant):
        return "required" if isinstance(value.value, str) and value.value.strip() else "optional"
    if isinstance(value, ast.Name) and value.id in params:
        annotation, none_default = params[value.id]
        if none_default or _admits_none(annotation):
            return "optional"
        # An unannotated parameter proves nothing about what it holds.
        return "required" if annotation is not None else "unknown"
    if (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
            and value.value.id in params):
        annotation, _ = params[value.value.id]
        if annotation is not None:
            cls = ast.unparse(annotation).strip("'\"").split(".")[-1]
            field = models.get(cls, {}).get(value.attr)
            if field:
                return field
    return "unknown"


def _site_keying(agent_values, function, models) -> str:
    """One word for a whole payload: is it certainly keyed by an agent?"""
    states = [_certainty(v, function, models) for v in agent_values]
    if "required" in states:
        return "required"      # at least one name is always there
    if not states:
        return "none"
    return "optional" if "optional" in states else "unknown"


def _broadcast_payloads():
    """Every `/ws` broadcast payload in the OSS tree, as
    (file, event, keying, keys, line).

    Discovers by callee NAME (`*.broadcast(...)` and local `_broadcast({...})`
    wrappers) rather than from a list of known sites, so a new publisher is
    found rather than assumed absent.

    Name resolution is scoped: a `broadcast(event_json)` is followed back to
    its dict literal using only the assignments of the function it sits in
    (module-level assignments for a module-level call). A whole-file `assigns`
    map would resolve `event` in one function from an `event = {...}` in
    another and classify the wrong payload — the file has fourteen locals
    called `event`. Results are keyed by (file, line) so the two passes cannot
    double-count.

    `keying` is `_site_keying` over the values of the agent-vocabulary keys;
    `keys` is every key the payload carries, `data.x` / `details.x` included.
    """
    models = _model_fields()
    found = {}
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith("enterprise/"):
            continue  # private submodule owns its own twin (the #1677 convention)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):  # pragma: no cover
            continue
        functions = [
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        scopes = [(tree, tree.body)] + [(fn, list(ast.walk(fn))) for fn in functions]
        for scope, assign_source in scopes:
            assigns = {
                n.targets[0].id: n.value
                for n in assign_source
                if isinstance(n, ast.Assign) and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
            }
            for node in ast.walk(scope):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                name = (
                    node.func.attr if isinstance(node.func, ast.Attribute)
                    else node.func.id if isinstance(node.func, ast.Name) else ""
                )
                if "broadcast" not in name or "filtered" in name:
                    continue
                payload = _resolve_payload(node.args[0], assigns)
                if payload is None:
                    continue
                items = _dict_keys(payload)
                event = next(
                    (v.value for k, v in items
                     if k in ("event", "type") and isinstance(v, ast.Constant)),
                    "<dynamic>",
                )
                keys, agent_values = [], []
                for key, value in items:
                    keys.append(key)
                    if key in _PAYLOAD_AGENT_KEYS:
                        agent_values.append(value)
                    nested = {"data": _DATA_AGENT_KEYS, "details": _DETAILS_AGENT_KEYS}.get(key)
                    if nested is not None and isinstance(value, ast.Dict):
                        for inner_key, inner_value in _dict_keys(value):
                            keys.append(f"{key}.{inner_key}")
                            if inner_key in nested:
                                agent_values.append(inner_value)
                # A function-scope hit supersedes the module-scope pass, which
                # only sees module-level assignments and may not resolve at all.
                found[(rel, node.lineno)] = (
                    rel, event, _site_keying(agent_values, scope, models), keys, node.lineno)
    return [found[key] for key in sorted(found)]


def test_the_guard_actually_finds_the_broadcast_sites():
    """A discovery guard that discovers nothing is a green test that proves
    nothing — pin the floor and the known-loud events."""
    payloads = _broadcast_payloads()
    assert len({(rel, line) for rel, _, _, _, line in payloads}) == len(payloads), (
        "the same call site was counted twice — the module and function passes "
        "are no longer deduped, which inflates the floor below into nonsense"
    )
    # 47 sites today. A floor, not a snapshot: deleting a broadcast is normal,
    # discovery silently resolving nothing is not.
    assert len(payloads) >= 30, f"only found {len(payloads)} /ws payloads — discovery broke"
    events = {event for _, event, _, _, _ in payloads}
    for expected in ("agent_activity", "agent_created", "operator_queue_new", "agent_shared"):
        assert expected in events, f"{expected} is no longer discovered"
    # The main `agent_activity` producer builds its payload as `thin_event({...})`
    # (trinity-enterprise#1856): the census must still read that dict.
    assert any(rel.endswith("activity_service.py") and event == "agent_activity"
               for rel, event, _, _, _ in payloads), (
        "the activity service's event is no longer discovered")
    # The classifier must still PROVE most sites: if a refactor made every
    # value "unknown", the review table would be asked to vouch for all of them.
    proven = [p for p in payloads if p[2] == "required"]
    assert len(proven) >= 25, f"only {len(proven)} sites are provably agent-keyed — the classifier broke"


def test_every_ws_payload_is_agent_keyed_or_explicitly_fleet_level():
    unclassified = []
    for rel, event, keying, _keys, lineno in _broadcast_payloads():
        if keying == "required":
            continue
        if (rel, event) in FLEET_LEVEL_ALLOWLIST:
            continue
        if keying == "unknown" and (rel, event) in KEYED_BY_REVIEW:
            continue
        unclassified.append(f"{rel}:{lineno} ({event}; agent key: {keying})")
    assert unclassified == [], (
        "these /ws broadcasts are not certain to name an agent the scope filter "
        "can read, so they may reach every authenticated client (ent#467, "
        "ent#1341): " + ", ".join(unclassified)
        + ". `optional` or `none`: key the payload unconditionally, or add it to "
        "FLEET_LEVEL_ALLOWLIST with the reason it is safe fleet-wide. `unknown`: "
        "pass the name as a `str` parameter, or add it to KEYED_BY_REVIEW with "
        "why the value cannot be empty."
    )


def test_an_optional_agent_key_cannot_be_vouched_for():
    """The review table is for values the guard cannot read, never for ones it
    can read as optional: those go out agent-less some of the time."""
    wrong = [
        f"{rel}:{lineno} ({event})"
        for rel, event, keying, _keys, lineno in _broadcast_payloads()
        if keying in ("optional", "none") and (rel, event) in KEYED_BY_REVIEW
        and (rel, event) not in FLEET_LEVEL_ALLOWLIST
    ]
    assert wrong == []


def test_the_dismiss_all_site_is_read_as_optional():
    """The case this guard was rebuilt for (ent#1341)."""
    site = [p for p in _broadcast_payloads() if p[:2] == ("routers/notifications.py", "notifications_cleared")]
    assert len(site) == 1 and site[0][2] == "optional"


def test_no_fleet_level_payload_names_a_person():
    """A payload that can reach every client carries no key saying who someone
    is — not the actor, not an owner, not an email."""
    leaks = []
    for rel, event, keying, keys, lineno in _broadcast_payloads():
        if keying == "required":
            continue          # delivered only to clients who can see the agent
        if (rel, event) not in FLEET_LEVEL_ALLOWLIST:
            continue          # reviewed-as-keyed sites are covered by the rule above
        for key in keys:
            if PERSON_KEY.search(key.split(".")[-1]):
                leaks.append(f"{rel}:{lineno} ({event}) carries `{key}`")
    assert leaks == [], "fleet-visible /ws payloads name a person: " + "; ".join(leaks)


def test_the_person_key_pattern_reads_the_names_that_have_leaked():
    for key in ("cleared_by", "responded_by_email", "user_email", "email", "actor", "owner_email", "user_id"):
        assert PERSON_KEY.search(key), key
    for key in ("count", "scope", "agent_name", "name", "id", "batch_id", "room_id", "seq", "type"):
        assert not PERSON_KEY.search(key), key


def test_every_allowlist_and_review_entry_still_names_a_real_site():
    live = {(rel, event) for rel, event, _, _, _ in _broadcast_payloads()}
    stale = sorted((FLEET_LEVEL_ALLOWLIST | set(KEYED_BY_REVIEW)) - live)
    assert stale == [], f"entries for sites that no longer exist: {stale}"


@pytest.mark.parametrize("source, expected", [
    ("async def f(agent_name: str):\n    x = {'type': 't', 'agent_name': agent_name}", "required"),
    ("async def f(agent_name: Optional[str] = None):\n    x = {'type': 't', 'agent_name': agent_name}", "optional"),
    ("async def f(agent_name: str | None):\n    x = {'type': 't', 'agent_name': agent_name}", "optional"),
    ("async def f(agent_name: str = None):\n    x = {'type': 't', 'agent_name': agent_name}", "optional"),
    ("async def f(agent_name):\n    x = {'type': 't', 'agent_name': agent_name}", "unknown"),
    ("async def f(row):\n    x = {'type': 't', 'agent_name': row['agent_name']}", "unknown"),
    ("async def f():\n    x = {'type': 't', 'agent_name': None}", "optional"),
    ("async def f():\n    x = {'type': 't', 'agent_name': 'alpha'}", "required"),
    ("async def f(body: DismissAllRequest):\n    x = {'type': 't', 'agent_name': body.agent_name}", "optional"),
    ("async def f(n: 'Notification'):\n    x = {'type': 't', 'agent_name': n.agent_name}", "required"),
    ("async def f(a: str, b: Optional[str]):\n    x = {'type': 't', 'source_agent': a, 'target_agent': b}", "required"),
    ("async def f():\n    x = {'type': 't', 'count': 3}", "none"),
])
def test_how_an_agent_key_is_read(source, expected):
    function = ast.parse(source).body[0]
    payload = function.body[0].value
    values = [v for k, v in _dict_keys(payload) if k in _PAYLOAD_AGENT_KEYS]
    assert _site_keying(values, function, _model_fields()) == expected


# ---------------------------------------------------------------------------
# No payload carries a turn's text (trinity-enterprise#1856)
# ---------------------------------------------------------------------------
#
# `thin_event` cuts the kinds it knows and passes every other kind whole, so a
# new event, or a new key on another kind, could carry a prompt or an answer and
# nothing would fail. This census reads the keys of every payload handed to a
# broadcast, on both streams, at any depth.
#
# Walking `src/backend` is enough: only the backend publishes to the bus. An
# agent cannot reach Redis (the two-network rule, #589), and the scheduler, the
# MCP server and the agent server have no publisher.

TEXT_KEY = re.compile(
    r"(^|_)(preview|message|prompt|response|output|error|reason|text|content)s?($|_)")

# Text-shaped keys reviewed by hand: (file, event, key) -> what the value is.
TEXT_KEYS_REVIEWED = {
    ("services/loop_service.py", "loop_completed", "stop_reason"): (
        "a word the loop engine chose (`max_runs_reached`, `error`, ...); the error text is "
        "stored on the loop row and is not sent"),
    ("shared_sessions/service.py", "room_closed", "stop_reason"): (
        "why a room closed: a platform word, or up to 50 characters its moderator typed when "
        "closing it. Never a message of the room; its text is read through the room's members-only route"),
}

# Payloads the census cannot read to the end, by the function that sends them.
UNREAD_REVIEWED = {
    ("main.py", "broadcast"): "the /ws manager itself: its callers are what this census reads",
    ("main.py", "broadcast_filtered"): "the /ws/events manager itself, the same",
    ("main.py", "_publish_live_connection_control"): "a control event for the workers, never sent to a client",
    ("services/activity_service.py", "_broadcast_activity_event"): (
        "`details` is built at run time and cut by `thin_event`'s allowlist "
        "(test_ent1856_event_stream_no_turn_text.py)"),
    ("services/ask_service.py", "_announce"): (
        "its trigger is a `_broadcast_payload({...})` dict, which this census reads where it is built"),
    ("services/loop_service.py", "_broadcast"): "a wrapper: the dict is read at each of its calls",
    ("shared_sessions/service.py", "_broadcast"): "a wrapper: the dict is read at each of its calls",
}
# The wrappers above. A call to one must itself hand over a dict the census can read.
_WRAPPERS = {("services/loop_service.py", "_broadcast"), ("shared_sessions/service.py", "_broadcast")}
_SENDS = {"broadcast", "broadcast_filtered", "publish"}
_OPEN_KEYS = {"data", "details", "payload"}  # a value here that is not a literal hides keys


def _called(call) -> str:
    return (call.func.attr if isinstance(call.func, ast.Attribute)
            else call.func.id if isinstance(call.func, ast.Name) else "")


def _is_send(call) -> bool:
    """A call that hands its payload straight to a manager or to the bus."""
    if not isinstance(call.func, ast.Attribute) or call.func.attr not in _SENDS:
        return False
    return call.func.attr != "publish" or "event_bus" in ast.unparse(call.func.value)


def _keys_of(node, assigns, prefix="") -> tuple:
    """(every key at any depth, whether some key cannot be read)."""
    keys, opaque = [], False
    for key, value in zip(node.keys, node.values):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            opaque = True  # a `**spread` or a computed key
            continue
        keys.append(prefix + key.value)
        inner = _resolve_payload(value, assigns)
        if inner is not None:
            more, hidden = _keys_of(inner, assigns, f"{prefix}{key.value}.")
            keys, opaque = keys + more, opaque or hidden
        elif key.value in _OPEN_KEYS and not isinstance(value, ast.Constant):
            opaque = True
    return keys, opaque


def _text_census(rel: str, source: str) -> tuple:
    """(text-shaped keys as (file, event, key, line), unread senders as (file, function, line))."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    wrappers = {fn for path, fn in _WRAPPERS if path == rel}
    hits, unread = set(), set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = _called(call)
        if "broadcast" not in name and not _is_send(call):
            continue
        scope = call
        while scope is not tree and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = parents[scope]
        body = list(ast.walk(scope)) if scope is not tree else tree.body
        assigns = {n.targets[0].id: n.value for n in body
                   if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name)}
        values = [*call.args, *(kw.value for kw in call.keywords)]
        dicts = [d for d in (_resolve_payload(v, assigns) for v in values) if d is not None]
        keys, opaque = [], False
        for payload in dicts:
            more, hidden = _keys_of(payload, assigns)
            keys, opaque = keys + more, opaque or hidden
        # `event["error"] = ...` and `event.update({...})` on a dict this call sends.
        sent = {n.id for v in values for n in ast.walk(v) if isinstance(n, ast.Name)}
        for node in body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    root, path = target, []
                    while isinstance(root, ast.Subscript):
                        part = root.slice
                        path.insert(0, part.value if isinstance(part, ast.Constant) else None)
                        root = root.value
                    if path and isinstance(root, ast.Name) and root.id in sent:
                        opaque = opaque or not isinstance(path[-1], str)
                        keys.append(".".join(str(p) for p in path))
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "update" and isinstance(node.func.value, ast.Name)
                  and node.func.value.id in sent):
                extra = _resolve_payload(node.args[0], assigns) if node.args else None
                more, hidden = _keys_of(extra, assigns) if extra is not None else ([], True)
                keys, opaque = keys + more, opaque or hidden
        event = next((v.value for d in dicts for k, v in _dict_keys(d)
                      if k in ("event", "type") and isinstance(v, ast.Constant)), None)
        if event is None:  # a wrapper called as `_broadcast("room_closed", {...})`
            event = next((a.value for a in call.args
                          if isinstance(a, ast.Constant) and isinstance(a.value, str)), "<dynamic>")
        hits |= {(rel, event, key, call.lineno) for key in keys if TEXT_KEY.search(key.split(".")[-1])}
        if (_is_send(call) or name in wrappers) and (opaque or not dicts):
            unread.add((rel, getattr(scope, "name", "<module>"), call.lineno))
    return hits, unread


@functools.lru_cache(maxsize=1)
def _whole_text_census() -> tuple:
    hits, unread = set(), set()
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith(("enterprise/", "venv/")):
            continue  # the private submodule owns its own twin (the #1677 convention)
        source = path.read_text(encoding="utf-8")
        if "broadcast" in source or "event_bus" in source:
            more_hits, more_unread = _text_census(rel, source)
            hits, unread = hits | more_hits, unread | more_unread
    return hits, unread


def test_no_broadcast_payload_carries_a_text_shaped_key():
    hits, _ = _whole_text_census()
    new = sorted(f"{rel}:{line} ({event}) carries `{key}`" for rel, event, key, line in hits
                 if (rel, event, key) not in TEXT_KEYS_REVIEWED)
    assert new == [], (
        "a live event is a trigger, not the turn (trinity-enterprise#1856): " + "; ".join(new)
        + ". Send the identifier and let the listener read the text over HTTP, which narrows it "
        "by tier. If the value is a word the code chose, add it to TEXT_KEYS_REVIEWED with that reason.")


def test_every_broadcast_payload_can_be_read_or_was_reviewed():
    _, unread = _whole_text_census()
    new = sorted(f"{rel}:{line} in {fn}" for rel, fn, line in unread
                 if (rel, fn) not in UNREAD_REVIEWED)
    assert new == [], (
        "this census cannot see which keys these payloads carry: " + "; ".join(new)
        + ". Build the payload as a dict literal at the call, or add the function to "
        "UNREAD_REVIEWED with what makes it safe.")


def test_every_text_census_entry_still_names_a_real_site():
    hits, unread = _whole_text_census()
    assert set(TEXT_KEYS_REVIEWED) == {hit[:3] for hit in hits}
    assert set(UNREAD_REVIEWED) == {site[:2] for site in unread}


@pytest.mark.parametrize("body, found", [
    ("await m.broadcast(json.dumps({'type': 'x', 'message_preview': p, 'error': e}))",
     {"message_preview", "error"}),
    ("await _broadcast({'type': 'x', 'response_preview': p})", {"response_preview"}),
    ("await m.broadcast_filtered({'type': 'x', 'details': {'prompt': p}})", {"details.prompt"}),
    ("await m.broadcast({'type': 'x', 'data': {'items': {'content': p}}})", {"data.items.content"}),
    ("event = {'type': 'x'}\n    event['output'] = p\n    await m.broadcast(json.dumps(event))", {"output"}),
    ("event = {'type': 'x', 'data': {}}\n    event['data']['text'] = p\n    await m.broadcast(event)", {"data.text"}),
    ("event = {'type': 'x'}\n    event.update({'reason': p})\n    await m.broadcast(event)", {"reason"}),
    ("await event_bus.publish({'type': 'x', 'errors': p}, scope=S)", {"errors"}),
    ("_broadcast('room_message', {'room_id': r, 'message': p})", {"message"}),
    ("await m.broadcast({'type': 'x', 'id': i, 'context_id': c, 'title': t})", set()),
])
def test_how_the_text_census_reads_a_payload(body, found):
    hits, unread = _text_census("services/new_service.py", f"async def f():\n    {body}\n")
    assert {hit[2] for hit in hits} == found
    assert unread == set()


@pytest.mark.parametrize("body", [
    "await m.broadcast(json.dumps(build()))",
    "await m.broadcast({'type': 'x', **extra})",
    "await m.broadcast({'type': 'x', 'data': row})",
    "event = {'type': 'x'}\n    event[k] = p\n    await m.broadcast(event)",
    "event = {'type': 'x'}\n    event.update(extra)\n    await m.broadcast_filtered(event)",
])
def test_a_payload_the_text_census_cannot_read_is_reported(body):
    _, unread = _text_census("services/new_service.py", f"async def f():\n    {body}\n")
    assert {site[:2] for site in unread} == {("services/new_service.py", "f")}


def test_a_call_to_a_wrapper_must_hand_over_a_dict_the_census_can_read():
    for rel, wrapper in _WRAPPERS:
        _, unread = _text_census(rel, f"async def f(event):\n    await {wrapper}(event)\n")
        assert {site[:2] for site in unread} == {(rel, "f")}


# ---------------------------------------------------------------------------
# The fleet-wide clear, end to end (trinity-enterprise#1341, #3392)
# ---------------------------------------------------------------------------

def _dismiss_all(monkeypatch, agent_name):
    """The real handler, with the database, audit and socket stubbed."""
    import asyncio
    from types import SimpleNamespace

    from models import DismissAllRequest
    from routers import notifications as router

    sent = []

    class _Socket:
        async def broadcast(self, message):
            sent.append(json.loads(message))

    class _Audit:
        async def log(self, **kwargs):
            return "evt"

    monkeypatch.setattr(router, "_websocket_manager", _Socket())
    monkeypatch.setattr(router, "platform_audit_service", _Audit())
    monkeypatch.setattr(router, "get_accessible_agents", lambda user: [{"name": "alpha"}])
    monkeypatch.setattr(router.db, "dismiss_all_notifications", lambda **kwargs: 3)
    clearer = SimpleNamespace(id=7, email="clearer@example.com", username="clearer", role="operator")
    request = SimpleNamespace(client=None, scope={"path": "/api/notifications/dismiss-all"})
    result = asyncio.run(router.dismiss_all_notifications(
        DismissAllRequest(agent_name=agent_name), request, clearer))
    assert result == {"dismissed": 3}
    return sent


def test_a_fleet_wide_clear_reaches_a_stranger_and_tells_them_only_a_count(monkeypatch):
    sent = _dismiss_all(monkeypatch, None)
    assert sent == [{"type": "notifications_cleared", "data": {"count": 3, "agent_name": None}}]
    payload = sent[0]
    # It IS delivered to an operator who shares no agent with the clearer…
    stranger = _slot(agents=set(), email="stranger@example.com")
    assert _event_is_visible(stranger, SCOPE_ALL, None, agent_names_in_payload(payload)) is True
    # …so nothing in it may say who cleared.
    assert "clearer" not in json.dumps(payload)


def test_a_clear_for_one_agent_is_keyed_and_withheld_from_a_stranger(monkeypatch):
    sent = _dismiss_all(monkeypatch, "alpha")
    assert sent == [{"type": "notifications_cleared", "data": {"count": 3, "agent_name": "alpha"}}]
    stranger = _slot(agents={"beta"})
    assert _event_is_visible(stranger, SCOPE_ALL, None, agent_names_in_payload(sent[0])) is False
