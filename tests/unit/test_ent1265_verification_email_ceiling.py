"""trinity-enterprise#1265 — verification emails have an instance-wide send ceiling.

Every surface that emails a sign-in code goes through
``EmailService.send_verification_code``. Each surface has its own caps (per
address, per sender, per IP, per bot); nothing bounded the total. The method now
checks one fixed limiter key (``VERIFICATION_EMAIL_MAX_PER_MINUTE`` per 60 s)
before any provider or relay is reached.

Pinned here, through the real method and the real limiter:

* the (N+1)th send in a window reaches no provider (console, SMTP, SendGrid,
  Resend, the relay), whatever the address;
* a refused send answers True, so no caller's reply changes: the public-link
  route, the account-bind route, Telegram / WhatsApp ``/login`` and the Slack
  email step answer a refused request exactly as an allowed one;
* a refusal logs a WARN that carries no address, local part, code or agent name;
* the window rolls (still refused just inside it, admitted just after);
* the count is shared by every worker on the same Redis and by every
  ``EmailService`` instance;
* the limiter runs off the event loop, and a limiter fault sends anyway (WARN);
* the setting: unset, blank or malformed gives the default; the compose files
  and ``.env.example`` carry the same default as the code.

No test here reads source text, and none prints an address or a code: provider
fakes count calls, they do not keep what was sent.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
ENV = "VERIFICATION_EMAIL_MAX_PER_MINUTE"
REDIS_KEY = "ratelimit:verification_email_ceiling:instance"
FAKE_CODE = "918273"            # obviously fake; never printed
FROM = "noreply@example.com"


def _addr(i) -> str:
    return f"person{i}@example.com"


def _run(coro):
    return asyncio.run(coro)


def _es():
    import services.email_service as es
    return es


@pytest.fixture(autouse=True)
def limiter(monkeypatch):
    """The in-process limiter, emptied, unless a test hands it a fake Redis."""
    from services import rate_limiter
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)
    rate_limiter.clear_inprocess()
    yield rate_limiter
    rate_limiter.clear_inprocess()


@pytest.fixture(autouse=True)
def _no_relay_no_policy():
    from services import login_policy_gate
    es = _es()
    es.clear_relay()
    login_policy_gate.clear_provider()
    yield
    es.clear_relay()
    login_policy_gate.clear_provider()


class _Provider:
    """A fake mail backend. Counts how often the provider client is reached."""

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.n = 0
        self.ok = True

    def use(self, kind: str, cls=None):
        es = _es()
        cls = cls or es.EmailService
        cfg = {
            "console": ("console", "", FROM),
            "smtp": ("smtp", "", FROM),
            "sendgrid": ("sendgrid", "", FROM),
            "resend": ("resend", "re_fake_key", FROM),
            "relay": ("console", "", FROM),
        }[kind]
        self.mp.setattr(cls, "_runtime_config", lambda self_: cfg)
        outer = self

        if kind == "console":
            def _console(self_, to, subject, body):
                outer.n += 1
                return outer.ok
            self.mp.setattr(cls, "_send_console", _console)
        elif kind == "smtp":
            self.mp.setattr(es, "SMTP_HOST", "smtp.example.invalid")
            self.mp.setattr(es, "SMTP_USER", "fake-user")
            self.mp.setattr(es, "SMTP_PASSWORD", "fake-password")

            class _SMTP:
                def __init__(self_, host, port, timeout=None):
                    outer.n += 1      # a connection to the provider was opened

                def __enter__(self_):
                    return self_

                def __exit__(self_, *a):
                    return False

                def starttls(self_):
                    pass

                def login(self_, user, password):
                    pass

                def sendmail(self_, frm, to, msg):
                    if not outer.ok:
                        raise RuntimeError("fake provider failure")

            self.mp.setattr(es.smtplib, "SMTP", _SMTP)
        elif kind in ("sendgrid", "resend"):
            if kind == "sendgrid":
                self.mp.setattr(es, "SENDGRID_API_KEY", "SG.fake-key")
            import httpx

            class _AsyncClient:
                def __init__(self_, *a, **k):
                    pass

                async def __aenter__(self_):
                    return self_

                async def __aexit__(self_, *a):
                    return False

                async def post(self_, url, json=None, headers=None):
                    outer.n += 1
                    return SimpleNamespace(status_code=200 if outer.ok else 500, text="fake")

            self.mp.setattr(httpx, "AsyncClient", _AsyncClient)
        elif kind == "relay":
            async def _relay_send(kind_, to, fields):
                outer.n += 1
                return outer.ok
            es.register_relay(lambda: True, _relay_send)
        return self


@pytest.fixture
def provider(monkeypatch):
    return _Provider(monkeypatch)


# ------------------------------------------------------------ T1: no provider

@pytest.mark.parametrize("kind", ["console", "smtp", "sendgrid", "resend", "relay"])
def test_send_over_the_ceiling_reaches_no_provider(kind, provider, monkeypatch):
    monkeypatch.setenv(ENV, "3")
    p = provider.use(kind)
    service = _es().EmailService()

    async def go():
        under = [await service.send_verification_code(_addr(i), FAKE_CODE, context_label="Trinity login")
                 for i in range(3)]
        reached_before = p.n
        over = await service.send_verification_code(_addr(3), FAKE_CODE, context_label="Trinity login")
        return under, reached_before, over

    under, reached_before, over = _run(go())
    assert under == [True, True, True] and reached_before == 3, "under the ceiling every send must reach the provider"
    assert p.n == 3, (
        f"the 4th verification email in the window reached the {kind} provider "
        f"({p.n} provider calls for a ceiling of 3): no instance-wide ceiling")
    assert over is True, "a refused send must answer True, so no caller's reply changes"


# ------------------------------------------------- T2: public-link HTTP route

def _real_routers_auth(monkeypatch):
    """`routers.public` imports from `routers.auth` at import time; a sibling
    suite may have parked a bare stub there, so load the real one for this test
    (the `test_ent720_email_binding.py` helper)."""
    import importlib
    import sys
    mod = sys.modules.get("routers.auth")
    if not hasattr(mod, "check_login_rate_limit"):
        monkeypatch.delitem(sys.modules, "routers.auth", raising=False)
        if not getattr(sys.modules.get("routers"), "__file__", None):
            monkeypatch.delitem(sys.modules, "routers", raising=False)
        mod = importlib.import_module("routers.auth")
    monkeypatch.setattr(sys.modules["routers"], "auth", mod, raising=False)


@pytest.fixture
def public_client(monkeypatch, provider):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    _real_routers_auth(monkeypatch)
    import routers.public as rp

    db = MagicMock()
    db.count_recent_verification_requests.return_value = 0
    db.create_verification.return_value = {"code": FAKE_CODE, "expires_in_seconds": 600}
    monkeypatch.setattr(rp, "db", db)
    monkeypatch.setattr(rp, "_get_client_ip", lambda r: "203.0.113.5")
    monkeypatch.setattr(rp, "check_public_link_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(rp, "_validate_public_link", lambda t: {"id": "L1", "agent_name": "my-agent"})
    monkeypatch.setattr(rp.public_chat_service, "agent_requires_email", lambda a: True)
    p = provider.use("resend", cls=type(rp.email_service))
    app = FastAPI()
    app.include_router(rp.router)
    return TestClient(app), p


def test_public_link_reply_is_unchanged_when_the_ceiling_refuses(public_client, monkeypatch):
    monkeypatch.setenv(ENV, "3")
    client, p = public_client
    replies = [client.post("/api/public/verify/request", json={"token": "t", "email": _addr(i)})
               for i in range(4)]
    assert [r.status_code for r in replies[:3]] == [200, 200, 200]
    assert p.n == 3, f"the 4th public-link code reached the provider ({p.n} calls, ceiling 3)"
    assert (replies[3].status_code, replies[3].content) == (replies[2].status_code, replies[2].content), \
        "a refused send must not change the public-link reply"


# ------------------------------------------------ T3: account-bind HTTP route

@pytest.fixture
def bind_client(monkeypatch, provider):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import users as ur

    db = MagicMock()
    db.get_user_by_email.return_value = None
    db.count_recent_codes_for_purpose.return_value = 0
    db.create_login_code.return_value = {"code": FAKE_CODE, "expires_in_seconds": 600}
    monkeypatch.setattr(ur, "db", db)
    monkeypatch.setattr(ur, "_email_can_be_delivered", lambda: True)
    monkeypatch.setattr(ur.platform_audit_service, "log", AsyncMock())
    p = provider.use("resend")
    app = FastAPI()
    app.include_router(ur.router)
    app.dependency_overrides[ur.get_current_user] = lambda: ur.User(
        id=1, username="binder", email="binder@example.com", role="admin")
    return TestClient(app), p


def test_account_bind_reply_is_unchanged_when_the_ceiling_refuses(bind_client, monkeypatch):
    monkeypatch.setenv(ENV, "3")
    client, p = bind_client
    replies = [client.post("/api/users/me/email/code", json={"email": _addr(i)}) for i in range(4)]
    assert [r.status_code for r in replies[:3]] == [200, 200, 200]
    assert p.n == 3, f"the 4th bind code reached the provider ({p.n} calls, ceiling 3)"
    assert (replies[3].status_code, replies[3].content) == (replies[2].status_code, replies[2].content), \
        "a refused send must not change the account-bind reply"


# --------------------------------------------------- T4: channel replies

def _channel_message(sender):
    from adapters.base import NormalizedMessage
    return NormalizedMessage(
        sender_id=sender, text="", channel_id="c1", thread_id="1", timestamp="0", files=[],
        metadata={"bot_id": "b", "agent_name": "my-agent", "is_group": False,
                  "chat_type": "private", "username": sender},
    )


@pytest.mark.parametrize("mod_name,cls_name,getter", [
    ("adapters.telegram_adapter", "TelegramAdapter", "get_telegram_binding"),
    ("adapters.whatsapp_adapter", "WhatsAppAdapter", "get_whatsapp_binding"),
])
def test_channel_login_reply_is_unchanged_when_the_ceiling_refuses(mod_name, cls_name, getter, provider,
                                                                    monkeypatch):
    import importlib
    monkeypatch.setenv(ENV, "2")
    mod = importlib.import_module(mod_name)
    db = MagicMock()
    getattr(db, getter).return_value = {"id": 1, "agent_name": "my-agent"}
    db.count_recent_code_requests.return_value = 0
    db.create_login_code.return_value = {"code": FAKE_CODE}
    p = provider.use("resend", cls=mod.EmailService)
    adapter = getattr(mod, cls_name)()
    replies = []
    with patch.object(mod, "db", db), patch("database.db", db), patch.object(mod, "_set_pending_login"):
        for i in range(3):   # distinct senders and addresses: under every per-path cap
            replies.append(_run(adapter._handle_login_command(_channel_message(f"u{i}"), f"/login {_addr(i)}")))
    assert p.n == 2, f"the 3rd /login code reached the provider ({p.n} calls, ceiling 2)"
    assert replies[2].replace(_addr(2), "X") == replies[1].replace(_addr(1), "X"), \
        "a refused send must not change the /login reply"


def test_slack_email_step_is_unchanged_when_the_ceiling_refuses(provider, monkeypatch):
    import adapters.slack_adapter as mod
    from adapters.base import NormalizedMessage
    monkeypatch.setenv(ENV, "2")
    db = MagicMock()
    db.get_slack_workspace_bot_token.return_value = "xoxb-fake"
    db.get_slack_connection_by_team.return_value = {"require_email": True, "link_id": "L1"}
    db.get_slack_user_verification.return_value = None
    db.get_slack_sign_in.return_value = None
    db.get_slack_pending_verification.return_value = {"state": "awaiting_email"}
    db.count_recent_code_requests.return_value = 0
    sent = []

    async def _send_message(token, channel, text, *a, **k):
        sent.append(text)

    p = provider.use("resend", cls=type(mod.email_service))
    adapter = mod.SlackAdapter()
    with patch.object(mod, "db", db), patch("database.db", db), \
            patch.object(mod.slack_service, "send_message", _send_message):
        for i in range(3):
            msg = NormalizedMessage(sender_id=f"U{i}", text=_addr(i), channel_id="D1", thread_id=None,
                                    timestamp="0", files=[], metadata={"team_id": "T1"})
            _run(adapter.handle_verification(msg))
    assert p.n == 2, f"the 3rd Slack code reached the provider ({p.n} calls, ceiling 2)"
    assert len(sent) == 3
    assert sent[2].replace(_addr(2), "X") == sent[1].replace(_addr(1), "X"), \
        "a refused send must not change the Slack reply"
    db.delete_slack_pending_verification.assert_not_called()


# ------------------------------------------------------------------ T5: WARN

def _record_texts(record):
    texts = [record.getMessage(), repr(record.args)]
    if record.exc_info:
        texts.append(logging.Formatter().formatException(record.exc_info))
    if record.exc_text:
        texts.append(record.exc_text)
    return texts


def test_refusal_logs_a_warn_with_no_address_or_code(provider, monkeypatch, caplog):
    monkeypatch.setenv(ENV, "1")
    provider.use("resend")
    service = _es().EmailService()
    local = "zq7private"
    target = f"{local}@example.com"
    _run(service.send_verification_code(_addr(0), FAKE_CODE))
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        _run(service.send_verification_code(target, FAKE_CODE, agent_name="secret-agent-name"))
    records = list(caplog.records)
    warns = [r for r in records if r.levelno == logging.WARNING and "instance-wide limit" in r.getMessage()]
    assert len(warns) == 1, f"a refused send must log one WARN naming the instance-wide limit (got {len(warns)})"
    leaks = sum(
        1 for r in records for t in _record_texts(r)
        if target in t or local in t or FAKE_CODE in t or "@" in t or "secret-agent-name" in t)
    assert leaks == 0, f"{leaks} log field(s) written during the refused send carry the address, code or agent"


# ------------------------------------------------------------------ T6: window

def test_the_window_rolls(provider, monkeypatch, limiter):
    clock = {"t": 1000.0}
    monkeypatch.setattr(limiter, "time", SimpleNamespace(time=lambda: clock["t"], monotonic=lambda: clock["t"]))
    monkeypatch.setenv(ENV, "2")
    p = provider.use("console")
    service = _es().EmailService()

    def send(i):
        return _run(service.send_verification_code(_addr(i), FAKE_CODE))

    send(0), send(1)
    assert p.n == 2
    send(2)
    assert p.n == 2, "the 3rd send in the window reached the provider: no ceiling"
    clock["t"] = 1059.0
    send(3)
    assert p.n == 2, "59 s later the window is still full"
    clock["t"] = 1061.0
    assert send(4) is True
    assert p.n == 3, "61 s later the window has rolled and a send is admitted"


# -------------------------------------------------- T7: one count, everywhere

def test_two_workers_on_one_redis_share_the_ceiling(provider, monkeypatch, limiter):
    import fakeredis
    server = fakeredis.FakeServer()
    worker_a, worker_b = fakeredis.FakeRedis(server=server), fakeredis.FakeRedis(server=server)
    current = {"r": worker_a}
    monkeypatch.setattr(limiter, "_get_redis", lambda: current["r"])
    monkeypatch.setenv(ENV, "3")
    p = provider.use("console")
    es = _es()
    for i in range(3):
        _run(es.EmailService().send_verification_code(_addr(i), FAKE_CODE))
    assert p.n == 3
    current["r"] = worker_b
    assert _run(es.EmailService().send_verification_code(_addr(3), FAKE_CODE)) is True
    assert p.n == 3, "a second worker on the same Redis sent past the ceiling the first one filled"
    assert worker_b.zcard(REDIS_KEY) == 3
    keys = sorted(k.decode() for k in worker_b.scan_iter())
    assert keys == [REDIS_KEY], "one fixed key, with nothing from the caller in it"
    assert limiter._inprocess_buckets == {}, "the shared Redis store must be used, not the per-worker fallback"


def test_singleton_and_fresh_instances_share_the_ceiling(provider, monkeypatch):
    monkeypatch.setenv(ENV, "2")
    p = provider.use("console")
    es = _es()
    _run(es.email_service.send_verification_code(_addr(0), FAKE_CODE))
    _run(es.EmailService().send_verification_code(_addr(1), FAKE_CODE))
    _run(es.EmailService().send_verification_code(_addr(2), FAKE_CODE))
    assert p.n == 2, "a fresh EmailService() must count against the same ceiling as the module singleton"


def test_concurrent_sends_admit_exactly_the_ceiling(provider, monkeypatch):
    monkeypatch.setenv(ENV, "4")
    p = provider.use("console")
    service = _es().EmailService()

    async def go():
        return await asyncio.gather(*[service.send_verification_code(_addr(i), FAKE_CODE) for i in range(9)])

    results = _run(go())
    assert results == [True] * 9
    assert p.n == 4, f"{p.n} of 9 concurrent sends reached the provider; the ceiling is 4"


def test_the_limiter_runs_off_the_event_loop(provider, monkeypatch, limiter):
    monkeypatch.setenv(ENV, "5")
    provider.use("console")
    threads = []
    real = limiter.check

    def spy(key, limit, window):
        threads.append(threading.get_ident())
        return real(key, limit, window)

    monkeypatch.setattr(limiter, "check", spy)

    async def go():
        loop_thread = threading.get_ident()
        await _es().EmailService().send_verification_code(_addr(0), FAKE_CODE)
        return loop_thread

    loop_thread = _run(go())
    assert len(threads) == 1, "the instance-wide ceiling was never checked"
    assert threads[0] != loop_thread, "the limiter's synchronous Redis call must not run on the event loop"


# ---------------------------------------------------------------- T8: fail-open

@pytest.mark.parametrize("provider_ok", [True, False])
def test_a_limiter_fault_sends_anyway(provider_ok, provider, monkeypatch, limiter, caplog):
    def _boom(*a, **k):
        raise RuntimeError("limiter bug")

    monkeypatch.setattr(limiter, "check", _boom)
    p = provider.use("resend")
    p.ok = provider_ok
    with caplog.at_level(logging.WARNING):
        result = _run(_es().EmailService().send_verification_code(_addr(0), FAKE_CODE))
    assert p.n == 1 and result is provider_ok, "a limiter fault must not withhold the mail or change its result"
    warns = [r for r in caplog.records
             if r.levelno == logging.WARNING and "limit could not be checked" in r.getMessage()]
    assert len(warns) == 1, "a limiter fault must be logged"
    assert not any("@" in t for t in _record_texts(warns[0])), "the fault WARN must carry no address"


# ---------------------------------------------------------------- T9: setting

def _admitted(provider, limiter, monkeypatch, value, cap=1000):
    """How many sends reach the provider before the first refusal (None: never refused)."""
    limiter.clear_inprocess()
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)
    p = provider.use("console")
    p.n = 0
    service = _es().EmailService()

    async def go():
        for i in range(cap):
            await service.send_verification_code(_addr(i), FAKE_CODE)
            if p.n == i:
                return p.n
        return None

    return _run(go())


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_or_blank_uses_the_default(value, provider, limiter, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        admitted = _admitted(provider, limiter, monkeypatch, value)
    assert admitted is not None, "1000 sends in a row all reached the provider: no instance-wide ceiling"
    assert admitted == _es().DEFAULT_VERIFICATION_EMAILS_PER_MINUTE
    assert not any(ENV in r.getMessage() for r in caplog.records), "an unset setting is not a mistake"


@pytest.mark.parametrize("value,expected", [("5", 5), (" 4 ", 4), ("1", 1)])
def test_a_positive_whole_number_sets_the_ceiling(value, expected, provider, limiter, monkeypatch):
    assert _admitted(provider, limiter, monkeypatch, value) == expected


@pytest.mark.parametrize("value", ["abc", "0", "-3", "2.5", "1e3"])
def test_a_bad_value_falls_back_to_the_default_and_warns(value, provider, limiter, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        admitted = _admitted(provider, limiter, monkeypatch, value)
    assert admitted is not None, "1000 sends in a row all reached the provider: no instance-wide ceiling"
    assert admitted == _es().DEFAULT_VERIFICATION_EMAILS_PER_MINUTE
    assert any(r.levelno == logging.WARNING and ENV in r.getMessage() for r in caplog.records), \
        "a malformed setting must be named in a WARN"


def test_a_huge_value_is_accepted(provider, limiter, monkeypatch):
    assert _admitted(provider, limiter, monkeypatch, "100000000000000000000", cap=200) is None


def test_the_setting_and_fault_warns_carry_no_address_code_or_agent(provider, monkeypatch, limiter, caplog):
    """The two WARNs this change adds besides the refusal one. The bad-setting
    WARN echoes the operator's own value, nothing a caller sent."""
    target, agent = "zq7private@example.com", "secret-agent-name"
    provider.use("resend")
    service = _es().EmailService()
    monkeypatch.setenv(ENV, "not-a-number")
    with caplog.at_level(logging.WARNING):
        _run(service.send_verification_code(target, FAKE_CODE, agent_name=agent))

        def _boom(*a, **k):
            raise RuntimeError("limiter bug")
        monkeypatch.setattr(limiter, "check", _boom)
        _run(service.send_verification_code(target, FAKE_CODE, agent_name=agent))
    ours = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == _es().logger.name
            and (ENV in r.getMessage() or "limit could not be checked" in r.getMessage())]
    assert len(ours) == 3, f"expected two bad-setting WARNs and one fault WARN, got {len(ours)}"
    leaks = sum(1 for r in ours for t in _record_texts(r)
                if "zq7private" in t or "@" in t or FAKE_CODE in t or agent in t)
    assert leaks == 0, f"{leaks} WARN field(s) carry the address, code or agent"


def test_a_redis_that_denies_the_limiter_commands_still_holds_the_ceiling(provider, monkeypatch, limiter):
    """Redis answers PING but refuses the sorted-set pipeline (a narrowed ACL):
    the limiter falls back to its per-worker count, so the ceiling still holds
    in this worker and nothing raises."""
    import fakeredis
    from redis.exceptions import ResponseError
    real = fakeredis.FakeRedis()

    class _Denied:
        def ping(self):
            return True

        def pipeline(self):
            pipe = real.pipeline()

            def _execute(*a, **k):
                raise ResponseError("NOPERM this user has no permissions to run the 'zadd' command")
            pipe.execute = _execute
            return pipe

    monkeypatch.setattr(limiter, "_get_redis", lambda: _Denied())
    monkeypatch.setenv(ENV, "2")
    p = provider.use("console")
    service = _es().EmailService()
    results = [_run(service.send_verification_code(_addr(i), FAKE_CODE)) for i in range(3)]
    assert results == [True, True, True]
    assert p.n == 2, f"{p.n} sends reached the provider with the Redis commands denied; the ceiling is 2"


# ------------------------------------------------------- T10: wiring / default

COMPOSE_FILES = ["docker-compose.yml", "docker-compose.prod.yml", "docker-compose.hosted.yml"]


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_compose_passes_the_setting_to_the_backend_with_the_code_default(name):
    yaml = pytest.importorskip("yaml")
    env = yaml.safe_load((ROOT / name).read_text())["services"]["backend"]["environment"]
    entries = [e for e in env if isinstance(e, str) and e.split("=", 1)[0] == ENV]
    assert len(entries) == 1, (
        f"{name}: the backend environment does not pass {ENV}; compose reads .env only for "
        f"interpolation, so an operator's value would never reach the container")
    default = _es().DEFAULT_VERIFICATION_EMAILS_PER_MINUTE
    assert entries[0] == f"{ENV}=${{{ENV}:-{default}}}", \
        f"{name}: the compose default must equal DEFAULT_VERIFICATION_EMAILS_PER_MINUTE ({default})"


def test_env_example_documents_the_setting_with_the_code_default():
    m = re.search(rf"^#\s*{ENV}=(\S+)\s*$", (ROOT / ".env.example").read_text(), re.MULTILINE)
    assert m, f".env.example must document {ENV} (commented out, so an unset value is not exported empty)"
    assert int(m.group(1)) == _es().DEFAULT_VERIFICATION_EMAILS_PER_MINUTE
