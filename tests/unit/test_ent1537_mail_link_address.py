"""Mail links use the address the instance answers at (abilityai/trinity-enterprise#1537).

A schedule's result mail and an agent invitation carry a link back to the
instance. They used to read ``FRONTEND_URL`` directly, which a private
instance no longer answers at. They now ask ``services.instance_address``,
whose registered resolver may name the address that answers; with none, or
one that fails or says nothing, ``FRONTEND_URL`` stands as before.

Drives the real mail builders (``schedule_result_email.send_run`` and
``agent_invite_service._deliver``) with ``send_html`` recorded.
"""
from __future__ import annotations

import asyncio

import pytest

from services import agent_invite_service as invite
from services import email_service as email_module
from services import instance_address
from services import schedule_result_email as sre

PUBLIC = "https://alpha.example.org"
TAILNET = "https://alpha.tail1234.ts.net"


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def send_html(to, subject, *, intro, paragraphs=None, cta=None, relay=None, raise_refusal=False):
        calls.append({"cta": cta, "paragraphs": paragraphs, "relay": relay})
        return True

    monkeypatch.setattr(email_module.email_service, "send_html", send_html)
    monkeypatch.setattr(invite.email_service, "send_html", send_html)
    monkeypatch.setattr(invite, "_inviter_label", lambda username: "Ada")
    monkeypatch.setenv("FRONTEND_URL", PUBLIC + "/")
    monkeypatch.setattr(instance_address, "_resolver", None)
    monkeypatch.setattr(instance_address, "_known", None)
    return calls


def _register(answer):
    async def resolve():
        if isinstance(answer, Exception):
            raise answer
        return answer

    instance_address.register_address_resolver(resolve, lambda: answer if isinstance(answer, str) else None)


def _run_mail():
    asyncio.run(sre.send_run(to="p@example.org", agent_name="writer", title="daily", execution_id="e1",
                             succeeded=True, text="done"))


def _invite_mail():
    assert asyncio.run(invite._deliver("writer", "p@example.org", "ada")) is True


class TestRunResultMail:
    def test_no_resolver_links_to_frontend_url(self, sent):
        _run_mail()
        assert sent[0]["cta"] == ("Open it on your instance", f"{PUBLIC}/agents/writer/executions/e1")

    def test_private_instance_links_to_the_address_that_answers(self, sent):
        _register(TAILNET + "/")
        _run_mail()
        assert sent[0]["cta"][1] == f"{TAILNET}/agents/writer/executions/e1"
        assert sent[0]["relay"][1]["url"] == f"{TAILNET}/agents/writer/executions/e1"

    def test_resolver_with_nothing_to_say_keeps_frontend_url(self, sent):
        _register(None)
        _run_mail()
        assert sent[0]["cta"][1].startswith(PUBLIC + "/agents/")

    def test_failing_resolver_keeps_frontend_url_and_still_sends(self, sent):
        _register(RuntimeError("resolver down"))
        _run_mail()
        assert sent[0]["cta"][1].startswith(PUBLIC + "/agents/")


class TestAgentInvitationMail:
    def test_no_resolver_links_to_frontend_url(self, sent):
        _invite_mail()
        assert sent[0]["cta"] == ("Open the Workspace", f"{PUBLIC}/workspace")

    def test_private_instance_links_to_the_address_that_answers(self, sent):
        _register(TAILNET)
        _invite_mail()
        assert sent[0]["cta"] == ("Open the Workspace", f"{TAILNET}/workspace")
        assert f"at {TAILNET}/workspace" in sent[0]["paragraphs"][0]


class TestKnownAddress:
    def test_none_without_a_resolver(self, sent):
        assert instance_address.known_address() is None

    def test_reads_what_the_resolver_knows_without_asking(self, sent):
        _register(TAILNET + "/")
        assert instance_address.known_address() == TAILNET

    def test_a_raising_known_reader_reads_as_none(self, sent):
        def boom():
            raise RuntimeError("x")

        async def resolve():
            return None

        instance_address.register_address_resolver(resolve, boom)
        assert instance_address.known_address() is None


class TestHardeningStatus:
    """#1537 item 3: the hardening status describes the address that answers, never a closed one."""

    def _svc(self, monkeypatch, rows):
        from services import settings_service as m

        svc = m.SettingsService()
        monkeypatch.setattr(svc, "get_setting", lambda key, default=None: rows.get(key, default))
        return svc

    def test_an_open_instance_is_described_by_its_public_address(self, sent, monkeypatch):
        svc = self._svc(monkeypatch, {"public_chat_url": "http://203.0.113.5"})
        assert svc.get_install_tls_posture() == "http"

    def test_a_private_instance_is_described_by_the_address_that_answers(self, sent, monkeypatch):
        svc = self._svc(monkeypatch, {"public_chat_url": "http://203.0.113.5"})
        _register(TAILNET)
        assert svc.get_install_tls_posture() == "https-domain"

    def test_a_raising_reader_falls_back_to_the_configured_address(self, sent, monkeypatch):
        def boom():
            raise RuntimeError("x")

        async def resolve():
            return None

        instance_address.register_address_resolver(resolve, boom)
        svc = self._svc(monkeypatch, {"public_chat_url": "http://203.0.113.5"})
        assert svc.get_install_tls_posture() == "http"
