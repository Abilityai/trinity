"""Regression tests for #5163: a paused room mention chain stops unwinding across sibling branches."""
from __future__ import annotations

import asyncio
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, text

import shared_sessions.router as rooms_router
from models import User
from shared_sessions import db as rooms_db
from shared_sessions import service as rooms_service

NOW = "2026-12-20T00:00:00.000000Z"


def _person(user_id: int = 2, username: str = "bob") -> User:
    return User(
        id=user_id, username=username, email=f"{username}@example.com", role="creator",
        agent_name=None, connector_agent=None, portal_delegate=False,
        mcp_scope=None, mcp_key_id=None, mcp_key_name=None,
        vouched_source_agent=None, loopback_chain_depth=None, is_event_loopback=False,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-5163-rooms.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))

    from db.engine import get_engine
    from db.tables import agent_ownership, idempotency_keys, metadata, operator_queue, schedule_executions, users

    metadata.create_all(get_engine(), tables=[
        agent_ownership, users, schedule_executions, idempotency_keys, operator_queue,
    ])
    from db.schema import INDEXES, TABLES
    room_tables = (
        "enterprise_rooms", "enterprise_room_participants",
        "enterprise_room_messages", "room_gate_holds",
    )
    markers = tuple(f"{name}(" for name in room_tables)
    with get_engine().begin() as conn:
        for name in room_tables:
            conn.execute(text(TABLES[name]))
        for stmt in INDEXES:
            if any(marker in stmt for marker in markers):
                conn.execute(text(stmt))
        conn.execute(insert(users).values(
            id=2, username="bob", role="creator", email="bob@example.com",
            created_at=NOW, updated_at=NOW,
        ))
        for agent in ("agent-a", "agent-b", "agent-c", "agent-d"):
            conn.execute(insert(agent_ownership).values(
                agent_name=agent, owner_id=2, created_at=NOW,
            ))

    monkeypatch.setattr(rooms_service, "_broadcast", lambda *_a, **_k: None)
    monkeypatch.setattr(rooms_service, "_mark_agent_working", lambda *_a, **_k: None)
    monkeypatch.setattr(rooms_service, "_clear_agent_working", lambda *_a, **_k: None)
    from services import rate_limiter
    monkeypatch.setattr(
        rate_limiter, "check", lambda *_a, **_k: types.SimpleNamespace(allowed=True)
    )
    import dependencies
    monkeypatch.setattr(dependencies, "assert_agent_access", lambda *_a, **_k: None)

    calls, replies = [], {}

    async def _execute_task(**kwargs):
        calls.append(kwargs)
        agent = kwargs["agent_name"]
        reply = replies.get(agent, f"{agent} done")
        if callable(reply):
            reply = reply(kwargs)
        return types.SimpleNamespace(
            status="success", response=reply, cost=0.01, error=None,
            execution_id=f"ex_{agent}_{len(calls)}", session_id=f"sess_{agent}",
        )

    import services.task_execution_service as tes
    monkeypatch.setattr(
        tes, "get_task_execution_service",
        lambda: types.SimpleNamespace(execute_task=_execute_task),
    )

    room = rooms_service.create_room(
        _person(), "Trio", ["agent-a", "agent-b", "agent-c"], ttl_hours=0,
    )

    app = FastAPI()
    app.include_router(rooms_router.router)
    holder = {"principal": _person()}
    app.dependency_overrides[rooms_router.get_room_principal] = lambda: holder["principal"]
    yield types.SimpleNamespace(
        client=TestClient(app),
        room_id=room["id"],
        calls=calls,
        replies=replies,
        monkeypatch=monkeypatch,
    )
    app.dependency_overrides.clear()


def _rows(env, room_id=None):
    return rooms_db.get_messages(room_id or env.room_id)


def _of_kind(env, kind, room_id=None):
    return [m for m in _rows(env, room_id) if m["kind"] == kind]


def test_three_agent_fanout_stops_unwind_at_pause_with_single_pause_row(env):
    """Invariant (#5163): when a branching 3-agent cascade hits ROOM_MAX_CHAIN_DEPTH,
    enclosing `_wake_targets` frames unwind without waking earlier siblings, emitting one
    `chain_paused` row naming every pending target so `Continue` stays standing."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 3)
    env.replies["agent-a"] = "@agent-b @agent-c please review"
    env.replies["agent-b"] = "@agent-a @agent-c please check"
    env.replies["agent-c"] = "@agent-a @agent-b thoughts?"

    resp = env.client.post(f"/api/rooms/{env.room_id}/messages", json={"content": "@agent-a start"})
    assert resp.status_code == 200, resp.text

    # Depth 1: agent-a -> Depth 2: agent-b -> Depth 3: agent-a (hits depth cap = 3).
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-b", "agent-a"]

    pauses = _of_kind(env, "chain_paused")
    assert len(pauses) == 1
    pause = pauses[0]
    assert _rows(env)[-1]["seq"] == pause["seq"]
    assert pause["mentions"] == ["agent-b", "agent-c"]
    assert "agent-b and agent-c were next." in pause["content"]

    room_payload = env.client.get(f"/api/rooms/{env.room_id}").json()
    assert room_payload["paused_chain"] == {
        "seq": pause["seq"],
        "next": ["agent-b", "agent-c"],
    }


def test_root_multi_target_post_stops_second_root_target_on_pause(env):
    """Invariant (#5163): a human message mentioning multiple agents stops before waking
    remaining root targets when an earlier branch pauses at ROOM_MAX_CHAIN_DEPTH."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 2)
    env.replies["agent-a"] = "@agent-b your turn"
    env.replies["agent-b"] = "@agent-a back to you"
    env.replies["agent-c"] = "agent-c should never run"

    resp = env.client.post(
        f"/api/rooms/{env.room_id}/messages",
        json={"content": "@agent-a @agent-c begin"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["woke"] == ["agent-a"]
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-b"]

    pauses = _of_kind(env, "chain_paused")
    assert len(pauses) == 1
    assert pauses[0]["mentions"] == ["agent-a", "agent-c"]


def test_continue_after_branch_pause_wakes_all_pending_and_re_pauses_cleanly(env):
    """Invariant (#5163): Continue from a branch pause wakes pending targets at a fresh depth
    without leaking siblings if it hits the cap again."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 2)
    env.replies["agent-a"] = "@agent-b @agent-c ping"
    env.replies["agent-b"] = "@agent-a pong"
    env.replies["agent-c"] = "c answers cleanly"

    assert env.client.post(
        f"/api/rooms/{env.room_id}/messages", json={"content": "@agent-a go"}
    ).status_code == 200
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-b"]
    pause1 = _of_kind(env, "chain_paused")[0]
    assert pause1["mentions"] == ["agent-a", "agent-c"]

    # Continue resets depth; make agent-a quiet this round so agent-c also runs cleanly.
    env.replies["agent-a"] = "agent-a wraps up"
    env.calls.clear()
    c_resp = env.client.post(
        f"/api/rooms/{env.room_id}/continue", json={"seq": pause1["seq"]}
    )
    assert c_resp.status_code == 200, c_resp.text
    assert c_resp.json()["woke"] == ["agent-a", "agent-c"]
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-c"]
    assert env.client.get(f"/api/rooms/{env.room_id}").json()["paused_chain"] is None

    # Repeat where Continue itself hits the depth cap via first target: agent-c must not wake.
    env.replies["agent-a"] = "@agent-b ping2"
    env.replies["agent-b"] = "@agent-a @agent-c ping3"
    assert env.client.post(
        f"/api/rooms/{env.room_id}/messages", json={"content": "@agent-a @agent-c again"}
    ).status_code == 200
    pause2 = _of_kind(env, "chain_paused")[-1]
    assert pause2["mentions"] == ["agent-a", "agent-c"]
    env.calls.clear()
    c_resp2 = env.client.post(
        f"/api/rooms/{env.room_id}/continue", json={"seq": pause2["seq"]}
    )
    assert c_resp2.status_code == 200, c_resp2.text
    assert c_resp2.json()["woke"] == ["agent-a"]
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-b"]
    pause3 = _of_kind(env, "chain_paused")[-1]
    assert pause3["seq"] > pause2["seq"]
    assert pause3["mentions"] == ["agent-a", "agent-c"]


def test_sibling_already_advanced_past_source_not_woken_twice(env):
    """Invariant (#5163): if target C was already woken inside B's subtree and read/answered past
    A's message (`last_read_seq >= source_seq`), unwinding back to A does not stale-wake C."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 5)
    env.replies["agent-a"] = "@agent-b @agent-c both look"
    env.replies["agent-b"] = "@agent-c please confirm"
    env.replies["agent-c"] = "confirmed both"

    resp = env.client.post(
        f"/api/rooms/{env.room_id}/messages", json={"content": "@agent-a start"}
    )
    assert resp.status_code == 200, resp.text
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-b", "agent-c"]


def test_cascade_pause_in_one_room_does_not_pause_another_room(env):
    """Invariant: per-cascade pause state is scoped to its `room_id`, so posting into another
    room from inside a cascade never inherits the first room's paused flag."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 1)
    room2 = rooms_service.create_room(_person(), "Second", ["agent-c", "agent-d"], ttl_hours=0)

    def _reply_a(_kwargs):
        return "@agent-b stop here"

    env.replies["agent-a"] = _reply_a

    async def _both():
        await rooms_service.post_message(_person(), env.room_id, "@agent-a go")
        return await rooms_service.post_message(_person(), room2["id"], "@agent-c hi")

    res2 = asyncio.run(_both())
    assert res2["woke"] == ["agent-c"]
    assert [c["agent_name"] for c in env.calls] == ["agent-a", "agent-c"]
    assert len(_of_kind(env, "chain_paused", env.room_id)) == 1
    assert len(_of_kind(env, "chain_paused", room2["id"])) == 0


def test_closed_room_during_unwind_writes_no_chain_paused(env):
    """Edge case: if a branch closes the room (or the room closes mid-cascade) before the
    root finishes unwinding, no `chain_paused` offer is written into the closed room."""
    env.monkeypatch.setattr(rooms_service, "ROOM_MAX_CHAIN_DEPTH", 2)

    def _reply_a(_kwargs):
        return "@agent-b close-or-pause"

    def _reply_b(_kwargs):
        rooms_db.close_room(env.room_id, "closed_by_test", NOW)
        return "@agent-a after close"

    env.replies["agent-a"] = _reply_a
    env.replies["agent-b"] = _reply_b

    resp = env.client.post(f"/api/rooms/{env.room_id}/messages", json={"content": "@agent-a go"})
    assert resp.status_code == 200, resp.text
    assert _of_kind(env, "chain_paused") == []
    assert env.client.get(f"/api/rooms/{env.room_id}").json()["paused_chain"] is None
