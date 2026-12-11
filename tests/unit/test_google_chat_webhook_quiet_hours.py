"""GCHAT-QUIET — quiet hours on a Google Chat webhook binding (no network).

A binding may carry `quiet_hours`: `{timezone, days, start, end, bypass_min_priority}`.
Posts go out on `days` between `start` and `end` (local time in `timezone`).
Outside that window a post below `bypass_min_priority` is refused with
`held_quiet_hours` and the time the window next opens, so the caller holds it
and retries then; a post at or above it goes out at any time. Proves:

- validation: an IANA zone, day names, HH:MM with start before end, a known
  priority (default critical); an empty object clears the setting;
- the window: start inclusive, end exclusive, days in the binding's zone;
- next open: Friday evening -> Monday at start, weekends skipped, and both US
  DST changes (the Monday after each lands at local 07:00, not an hour off);
- the send paths: agent posts, Test and operator-queue notices are all held
  outside the window below the bypass, a critical post goes now, a binding
  without quiet hours is unchanged, and nothing reaches Google when held;
- the HTTP answer: 409, `detail.code == held_quiet_hours`, `opens_at`, Retry-After.
"""

import secrets
from datetime import datetime, timezone

import pytest

from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit]

AGENT = "ops-agent"
SPACE = "spaces/AAAAexample1"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key=AIzaFAKEkey-not-real_0123456789&token=fakeTokenValue-not-real%3D"
WORKDAY = {"timezone": "America/Los_Angeles", "days": ["mon", "tue", "wed", "thu", "fri"],
           "start": "07:00", "end": "15:00", "bypass_min_priority": "critical"}


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- policy

class TestValidate:
    def test_a_full_setting_is_normalized(self):
        from services import google_chat_quiet_hours as qh
        out = qh.normalize({"timezone": "America/Los_Angeles", "days": ["Mon", "tue", "WED", "thu", "fri"],
                            "start": "7:00", "end": "15:00", "bypass_min_priority": "Critical"})
        assert out == WORKDAY

    def test_bypass_defaults_to_critical(self):
        from services import google_chat_quiet_hours as qh
        out = qh.normalize({k: v for k, v in WORKDAY.items() if k != "bypass_min_priority"})
        assert out["bypass_min_priority"] == "critical"

    def test_days_keep_week_order_and_drop_repeats(self):
        from services import google_chat_quiet_hours as qh
        out = qh.normalize(dict(WORKDAY, days=["fri", "mon", "fri"]))
        assert out["days"] == ["mon", "fri"]

    @pytest.mark.parametrize("value", [None, {}])
    def test_empty_clears(self, value):
        from services import google_chat_quiet_hours as qh
        assert qh.normalize(value) is None

    @pytest.mark.parametrize("bad, words", [
        (dict(WORKDAY, timezone="Mars/Olympus"), "timezone"),
        (dict(WORKDAY, timezone=""), "timezone"),
        # A tz database directory, not a zone: some Pythons raise IsADirectoryError (an OSError) for it.
        (dict(WORKDAY, timezone="America"), "timezone"),
        (dict(WORKDAY, timezone="Etc"), "timezone"),
        (dict(WORKDAY, days=[]), "days"),
        (dict(WORKDAY, days=["monday"]), "days"),
        (dict(WORKDAY, days="mon"), "days"),
        (dict(WORKDAY, start="7am"), "start"),
        (dict(WORKDAY, end="25:00"), "end"),
        (dict(WORKDAY, start="15:00", end="07:00"), "before"),
        (dict(WORKDAY, start="07:00", end="07:00"), "before"),
        (dict(WORKDAY, bypass_min_priority="p1"), "bypass_min_priority"),
        (dict(WORKDAY, extra=1), "extra"),
        ("07:00-15:00", "object"),
    ])
    def test_bad_settings_are_refused_naming_the_field(self, bad, words):
        from services import google_chat_quiet_hours as qh
        with pytest.raises(qh.QuietHoursError) as e:
            qh.normalize(bad)
        assert words in str(e.value)


class TestWindow:
    @pytest.mark.parametrize("now, open_", [
        (utc(2026, 12, 8, 15, 0), True),     # Tue 07:00 PST: start is inside
        (utc(2026, 12, 8, 14, 59), False),   # Tue 06:59 PST
        (utc(2026, 12, 8, 22, 59), True),    # Tue 14:59 PST
        (utc(2026, 12, 8, 23, 0), False),    # Tue 15:00 PST: end is outside
        (utc(2026, 12, 12, 19, 0), False),   # Sat 11:00 PST
        (utc(2026, 12, 9, 2, 0), False),     # Tue 18:00 PST (already Wed in UTC)
    ])
    def test_is_open(self, now, open_):
        from services import google_chat_quiet_hours as qh
        assert qh.is_open(WORKDAY, now) is open_

    def test_open_now_means_next_open_is_now(self):
        from services import google_chat_quiet_hours as qh
        now = utc(2026, 12, 8, 18, 0)
        assert qh.next_open(WORKDAY, now) == now

    @pytest.mark.parametrize("now, opens", [
        (utc(2026, 12, 8, 13, 0), utc(2026, 12, 8, 15, 0)),    # Tue 05:00 PST -> same day 07:00
        (utc(2026, 12, 8, 23, 0), utc(2026, 12, 9, 15, 0)),    # Tue 15:00 -> Wed 07:00
        (utc(2026, 12, 11, 23, 0), utc(2026, 12, 14, 15, 0)),  # Fri 15:00 -> Mon 07:00
        (utc(2026, 12, 12, 4, 0), utc(2026, 12, 14, 15, 0)),   # Fri 20:00 -> Mon 07:00
        (utc(2026, 12, 13, 20, 0), utc(2026, 12, 14, 15, 0)),  # Sun 12:00 -> Mon 07:00
    ])
    def test_next_open(self, now, opens):
        from services import google_chat_quiet_hours as qh
        assert qh.next_open(WORKDAY, now) == opens

    def test_spring_forward_weekend(self):
        """US DST starts Sun 2026-03-08: Friday 16:00 PST -> Monday 07:00 PDT (14:00Z)."""
        from services import google_chat_quiet_hours as qh
        assert qh.next_open(WORKDAY, utc(2026, 3, 7, 0, 0)) == utc(2026, 3, 9, 14, 0)
        assert qh.is_open(WORKDAY, utc(2026, 3, 9, 14, 0)) is True
        assert qh.is_open(WORKDAY, utc(2026, 3, 9, 13, 59)) is False
        assert qh.is_open(WORKDAY, utc(2026, 3, 9, 22, 0)) is False   # 15:00 PDT

    def test_fall_back_weekend(self):
        """US DST ends Sun 2026-11-01: Friday 16:00 PDT -> Monday 07:00 PST (15:00Z)."""
        from services import google_chat_quiet_hours as qh
        assert qh.next_open(WORKDAY, utc(2026, 10, 30, 23, 0)) == utc(2026, 11, 2, 15, 0)
        assert qh.is_open(WORKDAY, utc(2026, 11, 2, 14, 30)) is False  # 06:30 PST
        assert qh.is_open(WORKDAY, utc(2026, 11, 2, 15, 0)) is True

    def test_another_zone(self):
        from services import google_chat_quiet_hours as qh
        cfg = dict(WORKDAY, timezone="Europe/Berlin", days=["sat"], start="09:00", end="10:00")
        assert qh.next_open(cfg, utc(2026, 12, 8, 12, 0)) == utc(2026, 12, 12, 8, 0)

    @pytest.mark.parametrize("priority, goes", [
        ("critical", True), ("high", False), ("medium", False), ("low", False), (None, False), ("bogus", False)])
    def test_bypass(self, priority, goes):
        from services import google_chat_quiet_hours as qh
        assert qh.bypasses(WORKDAY, priority) is goes

    def test_bypass_at_high(self):
        from services import google_chat_quiet_hours as qh
        cfg = dict(WORKDAY, bypass_min_priority="high")
        assert qh.bypasses(cfg, "high") and qh.bypasses(cfg, "critical") and not qh.bypasses(cfg, "medium")

    def test_hold_until(self):
        from services import google_chat_quiet_hours as qh
        fri_evening = utc(2026, 12, 12, 2, 0)
        assert qh.hold_until(None, "low", fri_evening) is None
        assert qh.hold_until(WORKDAY, "critical", fri_evening) is None
        assert qh.hold_until(WORKDAY, "medium", utc(2026, 12, 8, 18, 0)) is None
        assert qh.hold_until(WORKDAY, "medium", fri_evening) == utc(2026, 12, 14, 15, 0)


# --------------------------------------------------------------------------- send paths

@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com/")
    from database import db
    from services import google_chat_quiet_hours as qh
    from services import google_chat_webhook as client
    from services import google_chat_webhook_binding_service as svc
    from services import rate_limiter

    posts = []

    async def fake_post(url, text, *, thread_key=None, card=None, client=None, sleep=None):
        posts.append({"text": text, "thread_key": thread_key, "card": card})
        return {"name": f"{SPACE}/messages/m{len(posts)}", "thread": {"name": f"{SPACE}/threads/t"}}

    clock = {"now": utc(2026, 12, 12, 2, 0)}   # Fri 18:00 PST: outside the window
    monkeypatch.setattr(client, "post_message", fake_post)
    monkeypatch.setattr(rate_limiter, "enforce", lambda *a, **k: None)
    monkeypatch.setattr(qh, "_now", lambda: clock["now"])
    svc.set_webhook(AGENT, "alerts", webhook_url=URL, quiet_hours=WORKDAY)
    return db, svc, posts, clock


class TestBindingSetting:
    def test_set_describe_and_clear(self, world):
        db, svc, _, _ = world
        hook = svc.describe(AGENT)["webhooks"][0]
        assert hook["quiet_hours"] == WORKDAY
        assert db.get_google_chat_webhook(AGENT, "alerts")["quiet_hours"] == WORKDAY
        out = svc.set_webhook(AGENT, "alerts", message_prefix="x")   # other settings keep it
        assert out["webhooks"][0]["quiet_hours"] == WORKDAY
        out = svc.set_webhook(AGENT, "alerts", quiet_hours={})
        assert out["webhooks"][0]["quiet_hours"] is None

    def test_a_bad_setting_is_a_400(self, world):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            svc.set_webhook(AGENT, "alerts", quiet_hours=dict(WORKDAY, timezone="Nowhere/Here"))
        assert e.value.status_code == 400 and "timezone" in e.value.detail

    def test_targets_say_when_the_window_opens(self, world):
        _, svc, _, clock = world
        t = svc.list_targets(AGENT)["webhooks"][0]
        assert t["quiet_hours"] == WORKDAY and t["quiet_now"] is True
        assert t["opens_at"] == "2026-12-14T15:00:00Z"
        clock["now"] = utc(2026, 12, 14, 16, 0)
        t = svc.list_targets(AGENT)["webhooks"][0]
        assert t["quiet_now"] is False and t["opens_at"] is None


@pytest.mark.asyncio
class TestSendPaths:
    async def test_an_ordinary_post_is_held_outside_the_window(self, world):
        _, svc, posts, _ = world
        with pytest.raises(svc.QuietHoursHeld) as e:
            await svc.post_agent_message(AGENT, "alerts", message="Digest: 3 proposals waiting")
        assert e.value.status_code == 409
        assert e.value.opens_at == utc(2026, 12, 14, 15, 0)
        assert "2026-12-14T15:00:00Z" in e.value.detail and posts == []

    async def test_priority_below_the_bypass_is_held_too(self, world):
        _, svc, posts, _ = world
        with pytest.raises(svc.QuietHoursHeld):
            await svc.post_agent_message(AGENT, "alerts", message="P2 thing", priority="high")
        assert posts == []

    async def test_a_critical_post_goes_now(self, world):
        _, svc, posts, _ = world
        out = await svc.post_agent_message(AGENT, "alerts", message="P1 service is down", priority="critical")
        assert out["sent"] is True and len(posts) == 1

    async def test_inside_the_window_everything_goes(self, world):
        _, svc, posts, clock = world
        clock["now"] = utc(2026, 12, 14, 15, 0)   # Mon 07:00 PST
        out = await svc.post_agent_message(AGENT, "alerts", message="Digest", priority="low")
        assert out["sent"] is True and len(posts) == 1

    async def test_test_is_held_outside_the_window(self, world):
        _, svc, posts, _ = world
        with pytest.raises(svc.QuietHoursHeld):
            await svc.test_webhook(AGENT, "alerts")
        assert posts == []

    async def test_a_binding_without_quiet_hours_is_unchanged(self, world):
        _, svc, posts, _ = world
        svc.set_webhook(AGENT, "other", webhook_url=URL)
        out = await svc.post_agent_message(AGENT, "other", message="any time")
        assert out["sent"] is True and len(posts) == 1

    async def test_a_held_post_records_no_error_on_the_binding(self, world):
        db, svc, _, _ = world
        with pytest.raises(svc.QuietHoursHeld):
            await svc.post_agent_message(AGENT, "alerts", message="later")
        assert db.get_google_chat_webhook(AGENT, "alerts")["last_error"] is None

    async def test_an_unknown_priority_is_a_400(self, world):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.post_agent_message(AGENT, "alerts", message="x", priority="P1")
        assert e.value.status_code == 400

    async def test_operator_queue_notices_follow_the_window(self, world):
        db, svc, posts, _ = world
        from services import google_chat_webhook_notify as notify
        svc.set_webhook(AGENT, "alerts", notify_min_priority="high")
        hook_created = db.get_google_chat_webhook(AGENT, "alerts")["created_at"]
        item = {"id": "oq-1", "agent_name": AGENT, "status": "pending", "type": "question",
                "priority": "high", "title": "Which window?", "created_at": hook_created}
        await notify.deliver_raised(item)
        assert posts == []
        await notify.deliver_raised(dict(item, id="oq-2", priority="critical"))
        assert len(posts) == 1


class TestHttpAnswer:
    def test_router_maps_a_hold_to_409_with_when(self, world):
        _, svc, _, _ = world
        from routers.google_chat_webhooks import _http
        err = svc.QuietHoursHeld("alerts", WORKDAY, utc(2026, 12, 14, 15, 0), now=utc(2026, 12, 14, 14, 0))
        http = _http(err)
        assert http.status_code == 409
        assert http.detail["code"] == "held_quiet_hours"
        assert http.detail["opens_at"] == "2026-12-14T15:00:00Z"
        assert http.detail["retry_after_seconds"] == 3600
        assert http.headers["Retry-After"] == "3600"
        assert http.headers["X-Trinity-Error-Code"] == "held_quiet_hours"


def test_a_tz_directory_that_raises_an_os_error_is_a_400_not_a_500(monkeypatch):
    # On a system tz database, ZoneInfo("America") can raise IsADirectoryError instead of ZoneInfoNotFoundError.
    from services import google_chat_quiet_hours as qh

    def _dir(key):
        raise IsADirectoryError(key)
    monkeypatch.setattr(qh, "_zone", _dir)
    with pytest.raises(qh.QuietHoursError, match="timezone"):
        qh.normalize(dict(WORKDAY, timezone="America"))
