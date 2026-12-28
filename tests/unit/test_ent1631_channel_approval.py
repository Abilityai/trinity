"""abilityai/trinity-enterprise#1631: a seated person answers an agent's approval
from a private Telegram chat the platform verified.

`/approvals` lists the approvals the sender can decide, each with a code only
the platform can make for that sender and that exact text; `/answer <code>
<number>` records the decision with the person and the door. Both are platform
commands: they never reach the agent.

Harness: the real webhook transport (secret header included), the real Telegram
adapter, the real ask sink and queue on SQLite, real accounts, shares and chat
links. The seat provider is a stand-in registered through the public seam; the
Bot API send, the mail send and the channel router are recorders.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _run_sql, scalar as _scalar  # noqa: E402,F401

pytestmark = pytest.mark.unit

SEATED, PRIMARY, MATE, OWNER, ADMIN, OTHER = "seated", "primary", "mate", "owner", "admin", "other"
TG = {SEATED: "3001", PRIMARY: "3002", MATE: "3003", OWNER: "3004", ADMIN: "3005", OTHER: "3006",
      "ghost": "3007", "unverified": "3999"}
CODE = re.compile(r"/answer ([A-Z2-7]{8})")
NOTHING = "Nothing waits here that you can answer."
NO_MATCH = "That code does not match an approval waiting for you."


class _Provider:
    """The seats: kind or role id -> emails. An exception is raised, None is
    "no answer"."""

    def __init__(self, **kinds):
        self.kinds, self.roles = kinds, {}

    def assignment_for(self, agent_name, triggered_by):
        return None

    def _answer(self, value):
        if isinstance(value, Exception):
            raise value
        return None if value is None else {"emails": list(value)}

    def people_for(self, agent_name, role):
        return self._answer(self.kinds.get(role, []))

    def people_for_role_id(self, agent_name, role_id):
        return self._answer(self.roles.get(role_id, []))


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from adapters.telegram_adapter import TelegramAdapter
    from adapters.transports import telegram_webhook
    from adapters.transports.telegram_webhook import TelegramWebhookTransport
    from database import db
    from db_models import UserCreate
    from services import ask_service, assignment_provider, email_service, rate_limiter

    tag = uuid.uuid4().hex[:8]
    agent = f"agent-1631-{tag}"
    email = {k: f"{k}-{tag}@example.com" for k in TG}
    ids = {}
    for who in (SEATED, PRIMARY, MATE, OWNER, ADMIN, OTHER):
        role = {ADMIN: "admin", OWNER: "creator"}.get(who, "user")
        db.create_user(UserCreate(username=f"{who}-{tag}", role=role, email=email[who]))
        ids[who] = db.get_user_by_email(email[who])["id"]
    db.register_agent_owner(agent, f"{OWNER}-{tag}")
    for who in (SEATED, PRIMARY, MATE, "ghost"):
        db.share_agent(agent, f"{OWNER}-{tag}", email[who])
    db.create_telegram_binding(agent_name=agent, bot_token="tok-fake", bot_id=f"9{int(tag, 16)}",
                               bot_username="askbot")
    binding = db.get_telegram_binding(agent)
    for who, uid in TG.items():
        if who != "unverified":
            db.set_telegram_verified_email(binding["id"], uid, email[who])

    provider = _Provider(approver=[email[SEATED]], primary=[email[PRIMARY]])
    assignment_provider.clear_provider()
    assignment_provider.register_provider(provider)
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)

    def no_redis():
        raise ConnectionError("no redis in a unit test")
    monkeypatch.setattr(telegram_webhook, "get_async_redis", no_redis)
    rate_limiter.clear_inprocess()

    sent, mails, agent_turns, audit, wakes = [], [], [], [], []

    async def send(self, bot_token, chat_id, text, **kw):
        sent.append(text)
        return {"message_id": 1}

    async def mail(self, to_email, subject, body, html_body=None):
        row = db.list_operator_queue_items(agent_name=agent, limit=1, status="responded")
        mails.append(SimpleNamespace(to=to_email, subject=subject, body=body, recorded=bool(row)))
        return True

    class _Audit:
        async def log(self, **kw):
            audit.append(kw)

    class _Router:
        async def handle_message(self, adapter, message):
            agent_turns.append(message.text)

    monkeypatch.setattr(TelegramAdapter, "_send_message", send)
    monkeypatch.setattr(email_service.EmailService, "send_email", mail)
    monkeypatch.setattr(ask_service, "platform_audit_service", _Audit())
    monkeypatch.setattr(ask_service, "_observers", [wakes.append])
    transport = TelegramWebhookTransport(TelegramAdapter(), _Router())
    counter = iter(range(1, 10_000))

    def say(who, text, *, chat_type="private", header=None, to=None, **extra):
        """One Telegram update through the real webhook; returns the replies."""
        b = db.get_telegram_binding(to or agent)
        uid = TG[who]
        chat = {"id": int(uid) if chat_type == "private" else -100, "type": chat_type}
        update = {"update_id": next(counter), "message": {
            "message_id": 1, "date": 1, "text": text, "chat": chat,
            "from": {"id": int(uid), "is_bot": False, "first_name": who}, **extra}}

        class _Request:
            headers = {"X-Telegram-Bot-Api-Secret-Token":
                       b["telegram_secret_token"] if header is None else header}

            async def body(self):
                return json.dumps(update).encode()

        async def go():
            out = await transport.handle_webhook(_Request(), b["webhook_secret"])
            for _ in range(200):
                await asyncio.sleep(0.005)
                if not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
                    break
            return out

        before = len(sent)
        say.result = asyncio.run(go())
        return sent[before:]

    def ask(to="approver", *, kind="approval", agent_name=None, raised_by="agent", **over):
        rid = over.pop("request_id", f"r-{uuid.uuid4().hex[:10]}")
        body = {"request_id": rid, "type": kind, "title": "Pay invoice",
                "question": "Release the payment?", "to": to}
        if kind == "approval":
            body.update(options=["Approve", "Deny"], proposal={"pay": "500", "ref": rid})
        body.update(over)
        name = agent_name or agent
        ask_service.raise_ask(name, body, raised_by=raised_by, channel="mcp")
        audit.clear()
        return next(r for r in db.list_operator_queue_items(agent_name=name, limit=50)
                    if r["request_id"] == rid)

    def row(item):
        return db.get_operator_queue_item(item["id"])

    def door(item):
        return _scalar("SELECT answered_via FROM operator_queue WHERE id=:i", i=item["id"])

    def code(who=SEATED, **kw):
        found = CODE.findall("\n".join(say(who, "/approvals", **kw)))
        assert found, sent[-3:]
        return found[0]

    def untouched(item):
        r = row(item)
        assert (r["status"], r["response"], door(item)) == ("pending", None, None)
        assert audit == [] and wakes == [] and mails == [] and agent_turns == []

    yield SimpleNamespace(**{k: v for k, v in locals().items() if k not in ("monkeypatch",)})
    assignment_provider.clear_provider()


def _patch_db(w, monkeypatch, name, fn):
    """On the shared object, and removed again: another file's `setattr` leaves
    its restored method there, which hides a patch on the class."""
    monkeypatch.setitem(vars(w.db), name, fn)


def _link_age(w, who, **delta):
    then = (datetime.now(timezone.utc) - timedelta(**delta)).isoformat().replace("+00:00", "Z")
    _run_sql("UPDATE telegram_chat_links SET verified_at=:t WHERE telegram_user_id=:u",
             t=then, u=TG[who])


# --- the person decides -----------------------------------------------------

class TestTheSeatedPersonAnswers:
    def test_the_answer_records_the_person_and_the_door(self, world):
        item = world.ask()
        cards = world.say(SEATED, "/approvals")
        text = "\n".join(cards)
        for part in ("Pay invoice", "Release the payment?", "pay", "500", "1. Approve", "2. Deny"):
            assert part in text, text
        reply = world.say(SEATED, f"/answer {CODE.findall(text)[0]} 1 go ahead")
        assert "Recorded" in reply[0] and "Approve" in reply[0], reply
        row = world.row(item)
        assert (row["status"], row["response"], row["response_text"]) == (
            "responded", "Approve", "go ahead")
        assert row["responded_by_email"] == world.email[SEATED]
        assert str(row["responded_by_id"]) == str(world.ids[SEATED])
        assert world.door(item) == "channel:telegram"
        assert world.agent_turns == []

    def test_the_audit_names_the_person_and_the_agent_is_woken_once(self, world):
        world.ask()
        world.say(SEATED, f"/answer {world.code()} 2")
        assert len(world.audit) == 1 and len(world.wakes) == 1
        entry = world.audit[0]
        assert str(entry["actor_user"].id) == str(world.ids[SEATED])
        assert entry["actor_user"].email == world.email[SEATED]
        assert entry["details"]["answered_via"] == "channel:telegram"

    @pytest.mark.parametrize("to,who", [("primary", PRIMARY), ("role:finance", SEATED)])
    def test_each_deciding_role(self, world, to, who):
        world.provider.roles["finance"] = [world.email[SEATED]]
        item = world.ask(to)
        world.say(who, f"/answer {world.code(who)} 1")
        assert world.row(item)["response"] == "Approve"

    def test_the_oldest_ask_comes_first_and_five_are_shown(self, world):
        for n in range(6):
            world.ask(title=f"Ask number {n}", priority="critical" if n == 5 else "low")
        cards = world.say(SEATED, "/approvals")
        shown = [m for m in cards if CODE.search(m)]
        assert [re.search(r"Ask number (\d)", m).group(1) for m in shown] == list("01234")
        assert "1 more" in cards[-1]


# --- who is refused ---------------------------------------------------------

class TestWhoIsRefused:
    def test_an_unverified_sender(self, world):
        item = world.ask()
        code = world.code()
        for text in ("/approvals", f"/answer {code} 1"):
            assert "/login" in world.say("unverified", text)[0]
        world.untouched(item)

    def test_a_link_thirty_days_old(self, world):
        item = world.ask()
        code = world.code()
        _link_age(world, SEATED, days=30)
        for text in ("/approvals", f"/answer {code} 1"):
            assert "verify again" in world.say(SEATED, text)[0].lower()
        world.untouched(item)

    @pytest.mark.parametrize("who", ["ghost", OTHER, MATE])
    def test_no_account_no_access_or_no_seat(self, world, who):
        item = world.ask()
        code = world.code()
        assert world.say(who, "/approvals") == [NOTHING]
        assert world.say(who, f"/answer {code} 1")[0].startswith((NOTHING, NO_MATCH))
        world.untouched(item)

    def test_a_deactivated_account(self, world):
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE users SET suspended_at='2026-01-01T00:00:00Z' WHERE id=:i",
                 i=world.ids[SEATED])
        assert world.say(SEATED, f"/answer {code} 1") == [NOTHING]
        world.untouched(item)

    def test_a_deactivated_account_that_the_door_match_let_through(self, world, monkeypatch):
        """The account is read again here: a match that still names a
        deactivated account shows it no card and records nothing."""
        from adapters import message_router
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE users SET suspended_at='2026-01-01T00:00:00Z' WHERE id=:i",
                 i=world.ids[SEATED])
        monkeypatch.setattr(message_router, "matched_account_detail",
                            lambda *a, **kw: (world.ids[SEATED], None))
        for text in ("/approvals", f"/answer {code} 1"):
            assert world.say(SEATED, text) == [NOTHING]
        world.untouched(item)

    def test_the_wrong_seat(self, world):
        item = world.ask("approver")
        code = world.code()
        assert world.say(PRIMARY, "/approvals") == [NOTHING]
        assert NO_MATCH in world.say(PRIMARY, f"/answer {code} 1")[0]
        world.untouched(item)

    def test_a_seat_lost_after_the_card_was_shown(self, world):
        item = world.ask()
        code = world.code()
        world.provider.kinds["approver"] = [world.email[MATE]]
        assert world.say(SEATED, f"/answer {code} 1") == [NOTHING]
        world.untouched(item)

    def test_without_a_seat_provider_nobody_answers(self, world):
        from services import assignment_provider
        assignment_provider.clear_provider()
        item = world.ask("primary")           # goes to the owner by default
        replies = world.say(OWNER, "/approvals")
        assert not CODE.search("\n".join(replies)) and "Workspace" in replies[0]
        world.untouched(item)

    def test_an_owner_standing_in_answers_in_the_workspace(self, world):
        world.provider.kinds["primary"] = []
        item = world.ask("primary")
        replies = world.say(OWNER, "/approvals")
        assert not CODE.search("\n".join(replies)) and "1 waits for you in the Workspace" in replies[0]
        world.untouched(item)

    def test_an_approver_standing_in_for_an_empty_primary_seat_answers(self, world):
        """abilityai/trinity-enterprise#1630: the row stays `to: primary`; the
        role that decides it is the approver's."""
        world.provider.kinds["primary"] = []
        _run_sql("UPDATE users SET email=NULL WHERE id=:i", i=world.ids[OWNER])
        item = world.ask("primary")
        code = world.code()
        assert world.say(MATE, "/approvals") == [NOTHING]
        world.untouched(item)
        world.say(SEATED, f"/answer {code} 1")
        row = world.row(item)
        assert (row["to_role"], row["status"], row["response"]) == ("primary", "responded", "Approve")
        assert row["responded_by_email"] == world.email[SEATED]

    def test_an_approver_who_stood_in_and_was_removed_does_not(self, world):
        world.provider.kinds["primary"] = []
        _run_sql("UPDATE users SET email=NULL WHERE id=:i", i=world.ids[OWNER])
        item = world.ask("primary")
        code = world.code()
        world.provider.kinds["approver"] = [world.email[MATE]]
        assert world.say(SEATED, f"/answer {code} 1") == [NOTHING]
        world.untouched(item)

    def test_a_group_chat(self, world):
        item = world.ask()
        code = world.code()
        reply = world.say(SEATED, f"/answer@askbot {code} 1", chat_type="group",
                          entities=[{"type": "bot_command", "offset": 0, "length": 14}])
        assert "private chat" in reply[0]
        world.untouched(item)

    def test_a_private_chat_that_is_not_the_senders_own(self, world):
        """Refused by the door itself, before anybody is matched: the reply says
        where the commands work, so a later check cannot be what refused."""
        item = world.ask()
        code = world.code()
        elsewhere = {"id": 555, "type": "private"}
        for text in ("/approvals", f"/answer {code} 1"):
            reply = world.say(SEATED, text, chat=elsewhere)
            assert len(reply) == 1 and "only in a private chat" in reply[0], reply
        world.untouched(item)

    def test_a_question_is_not_answered_here(self, world):
        item = world.ask(kind="question")
        assert not CODE.search("\n".join(world.say(SEATED, "/approvals")))
        world.untouched(item)

    def test_a_gate_decision_is_neither_shown_nor_answered(self, world):
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE operator_queue SET raised_by='gate' WHERE id=:i", i=item["id"])
        replies = world.say(SEATED, "/approvals")
        assert not CODE.search("\n".join(replies)) and "1 waits for you in the Workspace" in replies[0]
        assert NO_MATCH in world.say(SEATED, f"/answer {code} 1")[0]
        world.untouched(item)


class TestCouldNotCheck:
    """A failed lookup is "try again", never "nothing waits"."""

    def _refused(self, world, item, code):
        for text in ("/approvals", f"/answer {code} 1"):
            assert "could not check" in world.say(SEATED, text)[0].lower()
        world.untouched(item)

    def test_the_seat_provider_fails(self, world):
        item = world.ask()
        code = world.code()
        world.provider.kinds["approver"] = RuntimeError("down")
        self._refused(world, item, code)

    def test_the_seat_provider_answers_nonsense(self, world):
        item = world.ask()
        code = world.code()
        world.provider.people_for = lambda *_: {"emails": "not a list"}
        self._refused(world, item, code)

    def test_the_reach_lookup_fails(self, world, monkeypatch):
        from services import role_addressing
        item = world.ask()
        code = world.code()
        monkeypatch.setattr(role_addressing, "agent_reach", lambda *a: None)
        self._refused(world, item, code)

    def test_the_account_lookup_fails(self, world, monkeypatch):
        item = world.ask()
        code = world.code()

        def down(*a, **k):
            raise RuntimeError("down")
        _patch_db(world, monkeypatch, "get_user_by_email", down)
        self._refused(world, item, code)


# --- the code ---------------------------------------------------------------

class TestTheCode:
    def test_it_belongs_to_one_sender(self, world):
        world.provider.kinds["approver"] = [world.email[SEATED], world.email[PRIMARY]]
        item = world.ask()
        mine, theirs = world.code(SEATED), world.code(PRIMARY)
        assert mine != theirs
        assert NO_MATCH in world.say(PRIMARY, f"/answer {mine} 1")[0]
        world.untouched(item)

    def test_it_belongs_to_the_exact_text(self, world):
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE operator_queue SET proposal=:p WHERE id=:i",
                 p=json.dumps({"pay": "90000"}), i=item["id"])
        assert NO_MATCH in world.say(SEATED, f"/answer {code} 1")[0]
        world.untouched(item)

    def test_it_is_made_with_the_platform_secret(self, world, monkeypatch):
        import config
        world.ask()
        before = world.code()
        monkeypatch.setattr(config, "SECRET_KEY", "another-platform-secret")
        assert world.code() != before

    def test_it_is_not_logged(self, world, caplog):
        world.ask()
        with caplog.at_level("DEBUG"):
            code = world.code()
            world.say(SEATED, f"/answer {code} 1")
        assert code not in caplog.text


    def test_it_does_not_depend_on_anything_the_bot_holder_has(self, world):
        """The code is the same after the binding's webhook secrets are minted
        anew and the bot token is replaced: neither goes into it."""
        world.ask()
        before = world.code()
        _run_sql("UPDATE telegram_bindings SET telegram_secret_token='s2', webhook_secret='w2', "
                 "bot_token_encrypted=(SELECT bot_token_encrypted FROM telegram_bindings LIMIT 1) || ' '")
        assert world.code() == before

    def test_an_agent_is_never_given_the_platform_secret(self, world, monkeypatch):
        """The real environment builder of a new agent, with the secret set
        where the backend reads it."""
        import config
        from models import AgentConfig
        from services.agent_service import crud
        secret = "sentinel-" + secrets.token_hex(16)
        monkeypatch.setenv("SECRET_KEY", secret)
        monkeypatch.setattr(config, "SECRET_KEY", secret)
        monkeypatch.setenv("AGENT_AUTH_SECRET", secrets.token_hex(32))
        env, _ = crud._build_env_vars(
            AgentConfig(name=world.agent), SimpleNamespace(api_key="k"), "http://mcp",
            SimpleNamespace(github_repo_for_agent=None, github_pat_for_agent=None,
                            fork_upstream_repo=None, git_working_branch=None,
                            git_token_broker=False))
        assert env["AGENT_NAME"] == world.agent
        assert "SECRET_KEY" not in env and secret not in json.dumps(env)

    def test_the_readers_of_the_platform_secret_are_these(self):
        """A pin over the source, read by CI: a new reader of the signing secret
        is a deliberate change. None of these returns it: they sign or verify
        with it, or compare it on the internal routes."""
        import ast
        readers = set()
        for path in _BACKEND.rglob("*.py"):
            rel = path.relative_to(_BACKEND).as_posix()
            if rel.startswith(("enterprise/", "venv/", ".venv/")):
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Name) and node.id == "SECRET_KEY"
                        or isinstance(node, ast.Attribute) and node.attr == "SECRET_KEY"):
                    readers.add(rel)
        assert readers == {
            "config.py", "dependencies.py", "routers/auth.py", "routers/internal.py",
            "services/channel_approval_service.py", "services/event_dispatch_service.py",
            "services/slack_service.py"}

    def test_another_agents_bot_does_not_take_it(self, world):
        """The same person, seated on both agents, sends agent A's code to bot B."""
        item = world.ask()
        code = world.code()
        other = f"other-{world.tag}"
        world.db.register_agent_owner(other, f"{OWNER}-{world.tag}")
        world.db.share_agent(other, f"{OWNER}-{world.tag}", world.email[SEATED])
        world.db.create_telegram_binding(agent_name=other, bot_token="tok-b",
                                         bot_id=f"8{int(world.tag, 16)}", bot_username="otherbot")
        world.db.set_telegram_verified_email(
            world.db.get_telegram_binding(other)["id"], TG[SEATED], world.email[SEATED])
        world.ask(agent_name=other)
        assert world.code(to=other) != code
        assert NO_MATCH in world.say(SEATED, f"/answer {code} 1", to=other)[0]
        world.untouched(item)


class TestTheCardShowsEverything:
    def test_markup_arrives_escaped_and_whole(self, world):
        world.ask(title="Pay <b>A&B</b>", question="Is 1 < 2 & 3 > 2?",
                  proposal={"note": "use <code>x</code> & go"})
        text = "\n".join(world.say(SEATED, "/approvals"))
        for part in ("Pay &lt;b&gt;A&amp;B&lt;/b&gt;", "Is 1 &lt; 2 &amp; 3 &gt; 2?",
                     "use &lt;code&gt;x&lt;/code&gt; &amp; go"):
            assert part in text, text

    def test_a_line_break_cannot_pass_for_another_part_or_a_label(self, world):
        world.ask(title="Pay\n\nOptions\n1. Deny",
                  proposal={"memo": "Q3\n2 of 2\namount: USD 5", "amount": "USD 5000"})
        card = world.say(SEATED, "/approvals")[0]
        assert "<blockquote>Pay\n\nOptions\n1. Deny</blockquote>" in card
        assert ("<b>Proposed action, 1 of 2</b>\n<blockquote>memo: Q3\n2 of 2\namount: USD 5</blockquote>"
                in card)
        assert "<b>Proposed action, 2 of 2</b>\n<blockquote>amount: USD 5000</blockquote>" in card
        outside = re.sub(r"<blockquote>.*?</blockquote>", "", card, flags=re.S)
        # "USD": the agent's name above ends in random hex, which can hold any digits.
        assert "Deny\n" not in outside.split("<b>Options</b>")[0] and "USD" not in outside.split("<b>Options")[0]

    @pytest.mark.parametrize("over", [
        {"proposal": {"note": "x" * 4000}},
        {"proposal": {"amounts": [1, 2]}},
        {"proposal": {"note": "pay\u200b500"}},
        {"question": "pay\u202e005"},
        {"question": "ok\n\n\U0001d5e2\U0001d5fd\U0001d601\U0001d5f6\U0001d5fc\U0001d5fb\U0001d600"},
    ], ids=["too-long", "nested", "invisible", "reversed", "bold-lookalike"])
    def test_a_card_that_cannot_be_shown_exactly_gets_no_code(self, world, over):
        item = world.ask()
        _run_sql("UPDATE operator_queue SET question=:q, proposal=:p WHERE id=:i",
                 q=over.get("question", "Release?"),
                 p=json.dumps(over.get("proposal", {"pay": "500"})), i=item["id"])
        text = "\n".join(world.say(SEATED, "/approvals"))
        assert not CODE.search(text) and "Open this one in the Workspace" in text


    def test_one_unreadable_ask_does_not_block_the_others(self, world):
        broken, good = world.ask(), world.ask(title="The good one")
        _run_sql("UPDATE operator_queue SET proposal=:p WHERE id=:i",
                 p='{"note": "\\ud800"}', i=broken["id"])
        cards = world.say(SEATED, "/approvals")
        assert sum(bool(CODE.search(c)) for c in cards) == 1
        world.say(SEATED, f"/answer {CODE.findall(chr(10).join(cards))[0]} 1")
        assert world.row(good)["response"] == "Approve" and world.row(broken)["response"] is None

    def test_a_list_cut_short_says_so(self, world, monkeypatch):
        from services import channel_approval_service as cas
        world.ask()
        assert cas.MORE_THAN_READ not in "\n".join(world.say(SEATED, "/approvals"))
        monkeypatch.setattr(cas, "ROWS_READ", 1)
        assert cas.MORE_THAN_READ in world.say(SEATED, "/approvals")[-1]


# --- the ask ended or changed meanwhile --------------------------------------

class TestTheAskMoved:
    def test_already_answered(self, world):
        item = world.ask()
        code = world.code()
        world.say(SEATED, f"/answer {code} 1")
        assert "already answered" in world.say(SEATED, f"/answer {code} 2")[0]
        assert world.row(item)["response"] == "Approve"
        assert len(world.audit) == 1 and len(world.wakes) == 1 and len(world.mails) == 1

    def test_withdrawn_and_replaced(self, world):
        first, second = world.ask(), world.ask()
        codes = CODE.findall("\n".join(world.say(SEATED, "/approvals")))
        world.db.withdraw_operator_queue_item(world.agent, first["id"], reason="moot")
        assert "withdrew" in world.say(SEATED, f"/answer {codes[0]} 1")[0]
        world.ask(replaces=second["request_id"])
        assert "replaced" in world.say(SEATED, f"/answer {codes[1]} 1")[0]
        assert world.row(first)["response"] is None and world.row(second)["response"] is None

    def test_expired(self, world):
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE operator_queue SET expires_at='2026-01-01T00:00:00Z' WHERE id=:i",
                 i=item["id"])
        assert "expired" in world.say(SEATED, f"/answer {code} 1")[0]
        assert world.row(item)["response"] is None

    @pytest.mark.parametrize("change,says", [
        ("status='responded', response='Deny'", "already answered"),
        ("expires_at='2026-01-01T00:00:00Z'", "expired"),
    ], ids=["answered", "past-its-deadline"])
    def test_an_ended_ask_never_reaches_the_write(self, world, monkeypatch, change, says):
        """The write refuses an ended ask too; the door does not lean on it."""
        item = world.ask()
        code = world.code()
        _run_sql(f"UPDATE operator_queue SET {change} WHERE id=:i", i=item["id"])
        writes = []
        monkeypatch.setattr(world.ask_service, "answer", lambda row, **kw: writes.append(row["id"]))
        assert says in world.say(SEATED, f"/answer {code} 1")[0]
        assert writes == [] and world.mails == [] and world.agent_turns == []

    @pytest.mark.parametrize("stamped", [True, False], ids=["stamped", "unstamped"])
    def test_moved_between_the_check_and_the_write(self, world, monkeypatch, stamped):
        """The address is compared in the write itself, also on a primary row
        raised before the platform stamped its decider."""
        item = world.ask("primary")
        if not stamped:
            _run_sql("UPDATE operator_queue SET context=NULL WHERE id=:i", i=item["id"])
        code = world.code(PRIMARY)
        real = world.ask_service.answer

        def late(row, **kw):
            _run_sql("UPDATE operator_queue SET resolved_to=:r, addressed_to_email=:e WHERE id=:i",
                     r=json.dumps([world.email[MATE]]), e=world.email[MATE], i=item["id"])
            return real(row, **kw)
        monkeypatch.setattr(world.ask_service, "answer", late)
        assert "no longer waits" in world.say(PRIMARY, f"/answer {code} 1")[0]
        world.untouched(item)

    def test_the_agent_changed_its_file_entry(self, world):
        item = world.ask()
        code = world.code()
        _run_sql("UPDATE operator_queue SET sync_state='changed' WHERE id=:i", i=item["id"])
        assert "Workspace" in world.say(SEATED, f"/answer {code} 1")[0]
        assert not CODE.search("\n".join(world.say(SEATED, "/approvals")))
        world.untouched(item)

    @pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
    def test_a_failure_in_the_sink_is_never_reported_wrongly(self, world, monkeypatch, landed):
        item = world.ask()
        code = world.code()
        real = world.ask_service.answer

        def breaks(row, **kw):
            if landed:
                real(row, **kw)
            raise RuntimeError("the read after the write failed")
        monkeypatch.setattr(world.ask_service, "answer", breaks)
        reply = world.say(SEATED, f"/answer {code} 1")[0]
        if landed:
            assert "Recorded" in reply and len(world.mails) == 1
        else:
            assert "could not confirm" in reply
            world.untouched(item)

    @pytest.mark.parametrize("number", ["0", "3", "99"])
    def test_a_number_not_on_the_card(self, world, number):
        item = world.ask()
        assert "number from the card" in world.say(SEATED, f"/answer {world.code()} {number}")[0]
        world.untouched(item)


# --- the commands never reach the agent ---------------------------------------

class TestTheAgentNeverSeesThem:
    @pytest.mark.parametrize("text", [
        "/answer", "/answer ABCDEFGH", "/answers ABCDEFGH 1", "/approval", "/APPROVALS now",
        "/Answer\nABCDEFGH one", "/answer ABCDEFGH yes", "/answer: ABCDEFGH 1", "/answer, ABCDEFGH 1"])
    def test_near_forms_are_answered_by_the_platform(self, world, text):
        assert world.say(SEATED, text) and world.agent_turns == []

    @pytest.mark.parametrize("shape", ["/ANSWER {} 1", "/answer@AskBot {} 1", "/answer  {}   1", "/answer: {} 1"])
    def test_any_case_and_a_bot_suffix_still_answer(self, world, shape):
        item = world.ask()
        world.say(SEATED, shape.format(world.code()))
        assert world.row(item)["response"] == "Approve" and world.agent_turns == []

    @pytest.mark.parametrize("extra", [
        {"forward_origin": {"type": "user"}}, {"forward_date": 1}, {"via_bot": {"id": 5}}])
    def test_a_message_somebody_else_wrote_is_refused(self, world, extra):
        item = world.ask()
        code = world.code()
        assert "yourself" in world.say(SEATED, f"/answer {code} 1", **extra)[0]
        world.untouched(item)

    def test_plain_words_record_nothing(self, world):
        item = world.ask()
        world.say(SEATED, "I approve")
        assert world.agent_turns == ["I approve"] and world.row(item)["status"] == "pending"

    def test_a_group_command_for_another_bot_is_not_ours(self, world):
        from adapters.telegram_adapter import TelegramAdapter
        message = SimpleNamespace(metadata={"is_group": True, "bot_username": "askbot"})
        assert TelegramAdapter._approval_command(message, "/answer@otherbot X 1") is None
        assert TelegramAdapter._approval_command(message, "/answer@askbot X 1") == ("answer", "X 1")

    @pytest.mark.parametrize("text", ["/weather today", "/answer-mail now", "/answer_all"])
    def test_another_command_is_as_before(self, world, text):
        world.say(SEATED, text)
        assert world.agent_turns == [text]

    @pytest.mark.parametrize("album", [{}, {"media_group_id": "g1"}])
    def test_a_file_caption_is_not_an_answer_and_not_a_turn(self, world, album):
        item = world.ask()
        code = world.code()
        reply = world.say(SEATED, "", caption=f"/answer {code} 1",
                          photo=[{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}],
                          **album)
        assert "as a text message" in reply[0]
        world.untouched(item)

    def test_an_untagged_command_in_a_group_is_not_kept(self, world):
        item = world.ask()
        code = world.code()
        assert world.say(SEATED, f"/answer {code} 1", chat_type="group") == []
        world.untouched(item)

    def test_a_blocked_sender_gets_nothing(self, world, monkeypatch):
        item = world.ask()
        code = world.code()
        _patch_db(world, monkeypatch, "is_channel_client_blocked", lambda *a: True)
        assert world.say(SEATED, f"/answer {code} 1") == []
        assert world.say(SEATED, "", caption="/approvals",
                         photo=[{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]) == []
        world.untouched(item)

    @pytest.mark.parametrize("header", ["wrong", "", "wr\u00f6ng"])
    def test_a_wrong_secret_header_is_dropped(self, world, header):
        item = world.ask()
        code = world.code()
        assert world.say(SEATED, f"/answer {code} 1", header=header) == []
        assert world.say.result == {"ok": False}
        world.untouched(item)

    def test_help_names_the_commands(self, world):
        text = world.say(SEATED, "/help")[0]
        for command in ("/approvals", "/answer", "/login", "/logout", "/whoami"):
            assert command in text


class TestOtherChannels:
    def test_whatsapp_records_nothing(self, world):
        from adapters.base import NormalizedMessage
        from adapters.whatsapp_adapter import WhatsAppAdapter
        item = world.ask()
        code = world.code()
        message = NormalizedMessage(sender_id="whatsapp:+15550003001", text=f"/answer {code} 1",
                                    channel_id="c", thread_id=None, timestamp="",
                                    metadata={"agent_name": world.agent})
        assert asyncio.run(WhatsAppAdapter().handle_command(message)) is None
        world.untouched(item)


    def test_slack_has_no_such_command(self):
        from adapters.slack_adapter import SlackAdapter
        assert not hasattr(SlackAdapter, "handle_command")


# --- limits, receipts, notices -------------------------------------------------

class TestTheLimit:
    def test_the_twenty_first_command_reads_and_writes_nothing(self, world, monkeypatch):
        """Wrong codes count: nineteen of them and one good listing use it up."""
        item = world.ask()
        code = world.code()
        for _ in range(19):
            assert NO_MATCH in world.say(SEATED, "/answer AAAAAAAA 1")[0]
        reads = []
        real = world.db.get_telegram_chat_link
        _patch_db(world, monkeypatch, "get_telegram_chat_link",
                  lambda *a: (reads.append(a), real(*a))[1])
        reply = world.say(SEATED, f"/answer {code} 1")
        assert "Too many" in reply[0] and reads == []
        world.untouched(item)

    def test_it_is_per_sender(self, world):
        world.ask()
        for _ in range(21):
            world.say(MATE, "/approvals")
        assert world.code(SEATED)


class TestTheReceipt:
    def test_it_goes_to_the_account_after_the_record(self, world):
        world.ask()
        world.say(SEATED, f"/answer {world.code()} 1 secret note")
        assert len(world.mails) == 1
        mail = world.mails[0]
        assert mail.to == world.email[SEATED] and mail.recorded
        assert "Pay invoice" in mail.body and "Approve" in mail.body
        for hidden in ("Release the payment?", "500", "secret note", world.agent):
            assert hidden not in mail.body + mail.subject

    @pytest.mark.parametrize("outcome", ["false", "raise"])
    def test_a_failed_send_keeps_the_answer(self, world, monkeypatch, caplog, outcome):
        from services import email_service

        async def fail(self, *a, **k):
            if outcome == "raise":
                raise RuntimeError("smtp down")
            return False
        monkeypatch.setattr(email_service.EmailService, "send_email", fail)
        item = world.ask()
        assert "Recorded" in world.say(SEATED, f"/answer {world.code()} 1")[0]
        assert world.row(item)["response"] == "Approve"
        assert "the receipt of a recorded answer was not sent" in caplog.text


class TestTheNotice:
    def test_a_yes_that_will_not_run_the_action_says_so(self, world, monkeypatch):
        from services import approver_run_service as ars
        monkeypatch.setattr(ars, "card_notice", lambda row, **kw: {
            "code": ars.LIMITED, "reason": ars.ANSWERER_WITHOUT_ACCESS, "reach": ars.NO_REACH})
        world.ask()
        text = "\n".join(world.say(SEATED, "/approvals"))
        assert "will not run" in text
        assert "will not run" in world.say(SEATED, f"/answer {CODE.findall(text)[0]} 1")[0]


# --- the column -----------------------------------------------------------------

class TestTheDoorIsStored:
    def test_every_door_writes_its_own_name(self, world):
        item = world.ask()
        world.ask_service.answer(
            world.row(item), response="Approve", response_text=None,
            actor=world.ask_service.Actor(email=world.email[SEATED], via="platform_session"))
        assert world.door(item) == "platform_session"
        row = world.row(item)
        assert row["answered_through"] is None and "answered_via" not in row

    def test_a_machine_does_not_read_it(self):
        from routers import operator_queue as r
        for field in ("answered_via", "answered_through"):
            assert field not in r._MACHINE_ROW_FIELDS and field not in r._READBACK_FIELDS

    def test_the_workspace_card_names_telegram_only(self, world):
        from client_portal.asks import service as asks
        item = world.ask()
        world.say(SEATED, f"/answer {world.code()} 1")
        row = world.row(item)
        assert asks._project(row, viewer_email=world.email[SEATED]).answered_through == "Telegram"
        assert asks._project(row, viewer_email=world.email[OWNER]).answered_through is None

    def test_the_sqlite_upgrade_adds_it(self):
        import sqlite3
        from db.migrations import MIGRATIONS
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE operator_queue (id TEXT PRIMARY KEY)")
        step = dict(MIGRATIONS)["operator_queue_answered_via"]
        step(conn.cursor(), conn)
        step(conn.cursor(), conn)
        assert "answered_via" in [c[1] for c in conn.execute("PRAGMA table_info(operator_queue)")]


class TestTheReasonKeepingForms:
    """The yes/no answers other callers use did not change."""

    def test_door_match_is_the_detail_without_its_reason(self, world):
        from services import turn_tier_service as t
        fresh = datetime.now(timezone.utc).isoformat()
        for who in TG:
            person, reason = t.door_match_detail(world.db, world.agent, world.email[who],
                                                 link_verified_at=fresh)
            assert person == t.door_match(world.db, world.agent, world.email[who],
                                          link_verified_at=fresh)
            assert (person is None) == (reason is not None)

    def test_decides_reads_could_not_check_as_no(self, world):
        from services import role_addressing as ra
        me = world.email[SEATED]
        assert ra.decides_detail(world.agent, "approver", me, [me]) is True
        assert ra.decides_detail(world.agent, "approver", me, []) is False
        world.provider.kinds["approver"] = RuntimeError("down")
        assert ra.decides_detail(world.agent, "approver", me, [me]) is None
        assert ra.decides(world.agent, "approver", me, [me]) is False
