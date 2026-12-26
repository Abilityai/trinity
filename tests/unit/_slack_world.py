"""A Slack workspace around the real channel router, for tests that send Slack
events and read what came out.

Real: `SlackAdapter`, `ChannelMessageRouter`, agent and token resolution, the
access gate, the door match, the database. Replaced: Slack's HTTP client, the
agent container lookup and the turn dispatch, which writes the RUNNING row from
the keywords the router handed it, as `execute_task` does.
"""
from __future__ import annotations

import asyncio
import dataclasses
import itertools
from types import SimpleNamespace

TEAM = "T0SLACKW"
CHANNEL = "C0SLACKW"
SHARED_TOKEN = "xoxb-shared-bot"

_ts = itertools.count(1)


class SlackHTTP:
    """Slack's Web API: answers `users.info` from `profiles`, records posts.

    A bot sees the people of its own workspace only (`members`: token -> user
    ids; a token not listed sees everybody), and a direct message channel
    belongs to one bot (`dms`: (token, user) -> channel)."""

    def __init__(self):
        self.profiles: dict = {}
        self.members: dict = {}
        self.dms: dict = {}
        self.posts: list = []
        self.users_info_ok = True

    async def get(self, url, headers=None, params=None, **_):
        if url.endswith("/users.info"):
            if not self.users_info_ok:
                return _json({"ok": False, "error": "internal_error"})
            email = self.profiles.get(params["user"])
            return _json({"ok": True, "user": {"id": params["user"], "name": "p", "real_name": "P",
                                               "profile": {"email": email} if email else {}}})
        if url.endswith("/users.lookupByEmail"):
            found = [u for u, e in self.profiles.items() if e == params["email"] and self._sees(headers, u)]
            return _json({"ok": True, "user": {"id": found[0]}} if found
                         else {"ok": False, "error": "users_not_found"})
        return _json({"ok": True, "channel": {"name": "room"}})

    def _sees(self, headers, user):
        members = self.members.get(_token(headers))
        return members is None or user in members

    def dm_of(self, token, user):
        return self.dms.get((token, user)) or (f"D{user}" if token == SHARED_TOKEN else f"D{user}-{token}")

    async def post(self, url, headers=None, json=None, **_):
        if url.endswith("/conversations.open"):
            if not self._sees(headers, json["users"]):
                return _json({"ok": False, "error": "user_not_found"})
            return _json({"ok": True, "channel": {"id": self.dm_of(_token(headers), json["users"])}})
        if url.endswith("/chat.postMessage"):
            self.posts.append(SimpleNamespace(
                token=_token(headers),
                channel=json["channel"], text=json["text"].strip(), thread=json.get("thread_ts")))
        return _json({"ok": True, "ts": "1.1"})


def _token(headers):
    return (headers or {}).get("Authorization", "").removeprefix("Bearer ")


def _json(data):
    return SimpleNamespace(json=lambda: data)


class SlackWorld:
    def __init__(self, monkeypatch, db, agent):
        import adapters.message_router as mr
        import services.task_execution_service as tes
        from adapters.slack_adapter import SlackAdapter
        from services.slack_service import slack_service

        self.db, self.agent, self.mr = db, agent, mr
        self.http = SlackHTTP()
        self.adapter = SlackAdapter()
        self.turns: list = []
        self.status = "running"
        monkeypatch.setattr(slack_service, "_client", self.http)
        monkeypatch.setattr(mr, "get_agent_container",
                            lambda name: SimpleNamespace(status=self.status))
        monkeypatch.setattr(mr, "_rate_limit_buckets", type(mr._rate_limit_buckets)(list))
        monkeypatch.setattr(tes, "dispatch_and_await_terminal", self._dispatch)
        db.create_slack_workspace(TEAM, "W", SHARED_TOKEN, None)
        db.bind_slack_channel_to_agent(TEAM, CHANNEL, "room", agent, None, True)

    async def _dispatch(self, *, agent_name, message, triggered_by, service=None, **kw):
        from db.write_params import TaskExecutionFields

        names = {f.name for f in dataclasses.fields(TaskExecutionFields)}
        row = self.db.create_task_execution(
            agent_name=agent_name, message=message, triggered_by=triggered_by,
            fields=TaskExecutionFields(**{k: v for k, v in kw.items() if k in names}))
        self.turns.append(SimpleNamespace(id=row.id, agent=agent_name, message=message, kw=kw))
        return SimpleNamespace(status="success", response="ok", error=None, cost=0.0,
                               execution_id=row.id, context_used=None, context_max=None)

    # -- events ---------------------------------------------------------------

    def event(self, text, *, user, dm=True, team=TEAM, ts=None, thread=None, bot=None, channel=None):
        ts = ts or f"1700000000.{next(_ts):06d}"
        event = {"user": user, "text": text, "ts": ts}
        if dm:
            event.update(type="message", channel_type="im", channel=channel or f"D{user}")
        else:
            event.update(type="app_mention", channel=channel or CHANNEL)
        if thread:
            event["thread_ts"] = thread
        raw = {"team_id": team, "event": event}
        if bot:
            raw["authorizations"] = [{"user_id": bot}]
        return raw

    async def deliver(self, raw):
        """What a transport does with one event, but an error is not swallowed."""
        message = self.adapter.parse_message(raw)
        assert message is not None, "the adapter dropped the event"
        await self.mr.ChannelMessageRouter()._handle_message_inner(self.adapter, message)
        return message

    def send(self, text, *, user, **kw):
        """Deliver one message. Returns (the turn it started or None, the bot's
        own replies: every post except a turn's answer)."""
        turns, posts = len(self.turns), len(self.http.posts)
        asyncio.run(self.deliver(self.event(text, user=user, **kw)))
        new = self.turns[turns:]
        assert len(new) <= 1
        replies = [p for p in self.http.posts[posts:] if not (new and p.text == "ok")]
        return (new[0] if new else None), replies
