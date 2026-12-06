"""GCHAT-001 — Google Chat event decoding, guards and thread mapping (no network).

Covers `adapters/google_chat_adapter.py` and the text helpers in
`services/google_chat_service.py` against the recorded payloads in
`tests/fixtures/google_chat/`, each wrapped in a Pub/Sub `ReceivedMessage`
exactly as `projects.subscriptions.pull` returns it (base64 `data`):

- decoding of MESSAGE, ADDED_TO_SPACE and REMOVED_FROM_SPACE, the add-on
  envelope and a Workspace Events CloudEvent; poison data raises;
- a message from a bot (the app itself included) is never a turn;
- the space allow-list, the DM switch and the email allow-list refuse, each
  with a named verdict;
- a thread maps to one session whoever speaks in it; a DM maps per sender;
- a Workspace Events message counts only inside a thread the agent is in;
- replies go back into the same thread with the fallback reply option.
"""

import base64
import json
from pathlib import Path

import pytest

from adapters import google_chat_adapter as gca
from adapters.base import ChannelResponse, NormalizedMessage
from services import google_chat_service as svc

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "google_chat"
AGENT = "ops-agent"
ALERTS = "spaces/AAAAalerts"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _received(payload: dict, attributes: dict | None = None, message_id: str = "1001") -> dict:
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    msg = {"data": data, "messageId": message_id, "publishTime": "2026-12-01T15:04:06Z"}
    if attributes:
        msg["attributes"] = attributes
    return {"ackId": f"ack-{message_id}", "message": msg}


def _binding(**over) -> gca.BindingView:
    base = dict(
        agent_name=AGENT,
        allowed_spaces=[ALERTS],
        allowed_emails=[],
        allow_direct_messages=True,
    )
    base.update(over)
    return gca.BindingView(**base)


def _evaluate(event: dict, binding=None, adapter=None):
    adapter = adapter or gca.GoogleChatAdapter()
    return adapter.evaluate({"event": event, "binding": binding or _binding()})


class TestDecode:
    def test_interaction_message_round_trips_through_pubsub_data(self):
        ev = gca.decode_pubsub_message(_received(_fixture("message_mention.json")))
        assert ev["type"] == "MESSAGE"
        assert ev["message"]["name"] == "spaces/AAAAalerts/messages/msg-0001.msg-0001"
        assert gca.event_message_name(ev) == "spaces/AAAAalerts/messages/msg-0001.msg-0001"

    @pytest.mark.parametrize("name, kind", [
        ("added_to_space.json", "ADDED_TO_SPACE"),
        ("removed_from_space.json", "REMOVED_FROM_SPACE"),
    ])
    def test_membership_events_decode(self, name, kind):
        ev = gca.decode_pubsub_message(_received(_fixture(name)))
        assert ev["type"] == kind
        assert ev["space"]["name"] == ALERTS
        assert gca.event_message_name(ev) is None  # nothing to dedup a turn on

    def test_addon_envelope_decodes_to_the_same_shape(self):
        ev = gca.decode_pubsub_message(_received(_fixture("addon_message.json")))
        assert ev["type"] == "MESSAGE"
        assert ev["space"]["name"] == ALERTS
        assert ev["message"]["argumentText"] == " rerun the check"
        assert ev["user"]["email"] == "dana@example.com"

    def test_workspace_events_cloudevent_is_tagged(self):
        ev = gca.decode_pubsub_message(_received(
            _fixture("workspace_event_message_created.json"),
            attributes={"ce-type": "google.workspace.chat.message.v1.created",
                        "ce-source": "//chat.googleapis.com/spaces/AAAAalerts"},
        ))
        assert ev["type"] == "MESSAGE"
        assert ev["source"] == gca.SOURCE_WORKSPACE_EVENTS
        assert ev["space"]["name"] == ALERTS

    def test_other_cloudevent_types_are_unsupported(self):
        ev = gca.decode_pubsub_message(_received(
            {"reaction": {}}, attributes={"ce-type": "google.workspace.chat.reaction.v1.created"}))
        assert ev is None

    @pytest.mark.parametrize("data", ["%%%not-base64%%%", base64.b64encode(b"{not json").decode(), base64.b64encode(b"[1,2]").decode()])
    def test_poison_data_raises(self, data):
        with pytest.raises(gca.GoogleChatDecodeError):
            gca.decode_pubsub_message({"ackId": "a", "message": {"data": data, "messageId": "9"}})

    def test_missing_data_raises(self):
        with pytest.raises(gca.GoogleChatDecodeError):
            gca.decode_pubsub_message({"ackId": "a", "message": {"messageId": "9"}})


class TestEvaluate:
    def test_a_mention_in_an_allowed_space_is_a_turn(self):
        msg, verdict = _evaluate(_fixture("message_mention.json"))
        assert verdict == "accepted"
        assert msg.text == "why did the reflection refresh fail?"  # mention stripped
        assert msg.channel_id == ALERTS
        assert msg.thread_id == "spaces/AAAAalerts/threads/thread-0001"
        assert msg.sender_id == "users/111111111111111111111"
        assert msg.metadata["agent_name"] == AGENT
        assert msg.metadata["sender_email"] == "dana@example.com"
        assert msg.metadata["is_dm"] is False
        assert msg.metadata["channel_name"] == "Alerts"
        assert msg.metadata["sender_display_name"] == "Dana Example"
        assert msg.metadata["message_name"] == "spaces/AAAAalerts/messages/msg-0001.msg-0001"

    def test_parse_message_is_evaluate_without_the_verdict(self):
        adapter = gca.GoogleChatAdapter()
        raw = {"event": _fixture("message_mention.json"), "binding": _binding()}
        assert adapter.parse_message(raw).text == adapter.evaluate(raw)[0].text
        assert adapter.parse_message({"event": _fixture("message_from_bot.json"), "binding": _binding()}) is None

    def test_bot_messages_are_suppressed(self):
        msg, verdict = _evaluate(_fixture("message_from_bot.json"))
        assert msg is None and verdict == "bot_sender"

    def test_bot_user_without_sender_type_is_suppressed(self):
        ev = _fixture("message_mention.json")
        ev["message"].pop("sender")
        ev["user"]["type"] = "BOT"
        assert _evaluate(ev) == (None, "bot_sender")

    @pytest.mark.parametrize("name", ["added_to_space.json", "removed_from_space.json"])
    def test_membership_events_are_not_turns(self, name):
        assert _evaluate(_fixture(name)) == (None, "ignored_event_type")

    def test_a_space_that_is_not_listed_is_refused(self):
        msg, verdict = _evaluate(_fixture("message_mention.json"), _binding(allowed_spaces=["spaces/OTHER"]))
        assert msg is None and verdict == "space_not_allowed"
        assert verdict in gca.REFUSAL_VERDICTS

    def test_an_empty_space_list_refuses_every_space(self):
        assert _evaluate(_fixture("message_mention.json"), _binding(allowed_spaces=[]))[1] == "space_not_allowed"

    def test_dms_follow_the_switch_not_the_space_list(self):
        on = _evaluate(_fixture("message_dm.json"), _binding(allowed_spaces=[]))
        assert on[1] == "accepted" and on[0].metadata["is_dm"] is True
        off = _evaluate(_fixture("message_dm.json"), _binding(allow_direct_messages=False))
        assert off == (None, "dm_not_allowed")

    def test_email_allow_list_admits_listed_senders_case_insensitively(self):
        msg, verdict = _evaluate(_fixture("message_mention.json"), _binding(allowed_emails=["DANA@example.com"]))
        assert verdict == "accepted"

    def test_email_allow_list_refuses_others(self):
        assert _evaluate(_fixture("message_mention.json"), _binding(allowed_emails=["lee@example.com"]))[1] == "email_not_allowed"

    def test_email_allow_list_refuses_a_sender_with_no_email(self):
        ev = _fixture("message_mention.json")
        ev["message"]["sender"].pop("email")
        ev["user"].pop("email")
        assert _evaluate(ev, _binding(allowed_emails=["dana@example.com"]))[1] == "email_not_allowed"
        # Without a list the same sender is admitted (the agent's access policy still applies).
        assert _evaluate(ev)[1] == "accepted"

    def test_empty_text_is_not_a_turn(self):
        ev = _fixture("message_mention.json")
        ev["message"]["argumentText"] = "   "
        assert _evaluate(ev) == (None, "empty")

    def test_workspace_event_needs_an_active_thread(self, monkeypatch):
        adapter = gca.GoogleChatAdapter()
        seen = []
        monkeypatch.setattr(adapter, "is_active_thread", lambda agent, key: seen.append((agent, key)) or False)
        ev = gca.decode_pubsub_message(_received(
            _fixture("workspace_event_message_created.json"),
            attributes={"ce-type": "google.workspace.chat.message.v1.created"},
        ))
        assert _evaluate(ev, adapter=adapter) == (None, "not_active_thread")
        assert seen == [(AGENT, "spaces/AAAAalerts:spaces/AAAAalerts/threads/thread-0001")]
        monkeypatch.setattr(adapter, "is_active_thread", lambda agent, key: True)
        msg, verdict = _evaluate(ev, adapter=adapter)
        assert verdict == "accepted" and msg.text.startswith("thanks")


class TestSessionMapping:
    def test_everyone_in_a_thread_shares_one_session(self):
        adapter = gca.GoogleChatAdapter()
        a, _ = _evaluate(_fixture("message_mention.json"))
        other = _fixture("message_mention.json")
        other["message"]["sender"] = {"name": "users/333", "displayName": "Kim", "email": "kim@example.com", "type": "HUMAN"}
        other["user"] = other["message"]["sender"]
        b, _ = _evaluate(other)
        assert adapter.get_session_identifier(a) == adapter.get_session_identifier(b) == (
            "spaces/AAAAalerts:spaces/AAAAalerts/threads/thread-0001")

    def test_a_new_thread_is_a_new_session(self):
        adapter = gca.GoogleChatAdapter()
        a, _ = _evaluate(_fixture("message_mention.json"))
        ev = _fixture("message_mention.json")
        ev["message"]["thread"]["name"] = "spaces/AAAAalerts/threads/thread-0002"
        b, _ = _evaluate(ev)
        assert adapter.get_session_identifier(a) != adapter.get_session_identifier(b)

    def test_dm_sessions_are_per_sender(self):
        adapter = gca.GoogleChatAdapter()
        m, _ = _evaluate(_fixture("message_dm.json"))
        assert adapter.get_session_identifier(m) == "spaces/DDDDdirect:dm:users/222222222222222222222"

    def test_outbound_session_key_matches_inbound(self):
        m, _ = _evaluate(_fixture("message_mention.json"))
        assert gca.session_key_for_thread(ALERTS, "spaces/AAAAalerts/threads/thread-0001") == (
            gca.GoogleChatAdapter().get_session_identifier(m))

    def test_identity_keys(self):
        adapter = gca.GoogleChatAdapter()
        m, _ = _evaluate(_fixture("message_mention.json"))
        assert adapter.channel_type == "google_chat"
        assert adapter.get_rate_key(m) == "google_chat:ops-agent:users/111111111111111111111"
        assert adapter.get_source_identifier(m) == "google_chat:spaces/AAAAalerts:users/111111111111111111111"


@pytest.mark.asyncio
class TestIdentityAndReplies:
    async def test_verified_email_is_the_google_asserted_sender_email(self):
        m, _ = _evaluate(_fixture("message_mention.json"))
        assert await gca.GoogleChatAdapter().resolve_verified_email(m) == "dana@example.com"

    async def test_agent_and_reply_handle_come_from_the_binding(self, monkeypatch):
        from database import db
        adapter = gca.GoogleChatAdapter()
        m, _ = _evaluate(_fixture("message_mention.json"))
        monkeypatch.setattr(db, "get_google_chat_binding", lambda name: {"agent_name": name, "enabled": True} if name == AGENT else None, raising=False)
        assert await adapter.get_agent_name(m) == AGENT
        assert adapter.get_bot_token(m) == AGENT  # an opaque handle, never the key
        monkeypatch.setattr(db, "get_google_chat_binding", lambda name: {"agent_name": name, "enabled": False}, raising=False)
        assert await adapter.get_agent_name(m) is None

    async def test_send_response_replies_in_thread_and_splits(self, monkeypatch):
        adapter = gca.GoogleChatAdapter()
        sent = []

        async def fake_token(agent_name):
            assert agent_name == AGENT
            return "ya29.token"

        async def fake_create(token, space, text, thread_name=None, client=None):
            sent.append((token, space, text, thread_name))
            return {"name": f"{space}/messages/out-{len(sent)}", "thread": {"name": thread_name}}

        monkeypatch.setattr(adapter, "access_token_for", fake_token)
        monkeypatch.setattr(svc, "create_message", fake_create)
        long = "para one **bold**\n\n" + ("x" * 5000)
        await adapter.send_response(
            ALERTS,
            ChannelResponse(text=long, metadata={"bot_token": AGENT, "agent_name": AGENT}),
            thread_id="spaces/AAAAalerts/threads/thread-0001",
        )
        assert len(sent) >= 2
        assert all(s[1] == ALERTS and s[3] == "spaces/AAAAalerts/threads/thread-0001" for s in sent)
        assert sent[0][2].startswith("para one *bold*")
        assert all(len(s[2]) <= svc.CHAT_TEXT_LIMIT for s in sent)


    async def test_a_refused_reply_is_recorded_on_the_binding_and_raised(self, monkeypatch):
        from database import db

        adapter = gca.GoogleChatAdapter()
        recorded = []

        async def fake_token(agent_name):
            return "ya29.token"

        async def refuse(token, space, text, thread_name=None, client=None):
            raise svc.GoogleChatApiError(403, "Chat API 403: app is not a member of the space")

        monkeypatch.setattr(adapter, "access_token_for", fake_token)
        monkeypatch.setattr(svc, "create_message", refuse)
        monkeypatch.setattr(db, "record_google_chat_error", lambda a, e: recorded.append((a, e)), raising=False)
        with pytest.raises(svc.GoogleChatApiError):
            await adapter.send_response(
                ALERTS, ChannelResponse(text="hi", metadata={"agent_name": AGENT}), thread_id=None,
            )
        assert recorded and recorded[0][0] == AGENT and "403" in recorded[0][1]
        assert "ya29" not in recorded[0][1]


class TestTextHelpers:
    @pytest.mark.parametrize("md, chat", [
        ("**bold** and __also__", "*bold* and *also*"),
        ("# Heading", "*Heading*"),
        ("see [docs](https://example.com/x)", "see <https://example.com/x|docs>"),
        ("~~gone~~", "~gone~"),
        ("`code` stays", "`code` stays"),
        ("- item", "• item"),
    ])
    def test_markdown_to_chat(self, md, chat):
        assert svc.to_chat_text(md) == chat

    def test_code_blocks_are_left_alone(self):
        md = "```\n**not bold** [x](y)\n```"
        assert svc.to_chat_text(md) == md

    def test_split_prefers_paragraphs(self):
        parts = svc.split_text("a" * 10 + "\n\n" + "b" * 10, limit=15)
        assert parts == ["a" * 10, "b" * 10]

    def test_split_hard_cuts_a_long_line(self):
        parts = svc.split_text("z" * 25, limit=10)
        assert parts == ["z" * 10, "z" * 10, "z" * 5]

    @pytest.mark.parametrize("name, ok", [
        ("spaces/AAAAalerts", True),
        ("spaces/AAAA_b-c", True),
        ("spaces/../x", False),
        ("spaces/a/messages/b", False),
        ("rooms/x", False),
    ])
    def test_space_names_are_validated(self, name, ok):
        assert svc.is_valid_space_name(name) is ok

    def test_thread_names_must_belong_to_the_space(self):
        assert svc.is_valid_thread_name("spaces/A/threads/t1", "spaces/A")
        assert not svc.is_valid_thread_name("spaces/B/threads/t1", "spaces/A")
        assert not svc.is_valid_thread_name("spaces/A/threads/../x", "spaces/A")

    @pytest.mark.parametrize("project, sub, want", [
        ("proj-001", "chat-sub", "projects/proj-001/subscriptions/chat-sub"),
        ("proj-001", "projects/proj-002/subscriptions/sub-x", "projects/proj-002/subscriptions/sub-x"),
    ])
    def test_subscription_normalised(self, project, sub, want):
        assert svc.normalize_subscription(project, sub) == want

    @pytest.mark.parametrize("project, sub", [("", "chat-sub"), ("p", "a/b"), ("p", "projects/p/topics/t"), ("bad project", "s")])
    def test_subscription_rejected(self, project, sub):
        with pytest.raises(ValueError):
            svc.normalize_subscription(project, sub)
