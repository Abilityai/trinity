"""abilityai/trinity-enterprise#1872 (C5) — an optional separate consent at setup.

The registration-terms seam (``services/setup_registration``, #1329) gains an
OPTIONAL provider method: ``separate_consent(context) -> {version, sentence} | None``,
called with exactly ``{ip, time_zone}``. A provider may offer a separate consent
beside the registration terms; the platform shows it as its own unticked box and
records the person's decision; setup completes the same whether it is ticked,
unticked, stale, or never offered.

* ``GET /api/setup/registration-terms/consent?time_zone=`` — 404 unless setup is
  open, a provider applies and it has the method; else 200 ``{show: false}`` or
  ``{show: true, version, sentence}``. A provider fault reads as ``{show: false}``.
* ``SetAdminPasswordRequest.separate_consent = {version, agreed, time_zone}``.
* ``recorded_separate_consent()`` → ``{version, agreed, decided_at, ip, time_zone}``,
  kept in a reserved setting; ``agreed`` is true only for a tick on the version
  the provider still offers at submit.

Reuses the #1329 harness (fixture ``env``, ``FakeDB``) so the real handler runs.
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import BackgroundTasks, HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent1329_setup_registration_terms import (  # noqa: F401 — the fixture
    CODE, EMAIL, IP, PW, V1, FakeProvider, _seam, _setup, env,
)

pytestmark = pytest.mark.unit

CV1 = "consent-2026-12-24"
CV2 = "consent-2026-12-25"
SENTENCE = "You may agree to a separate consent. <a href='x'>not a link</a>"
TZ = "Europe/Berlin"
SETTING = "registration_separate_consent"
SHA1 = "ab" * 32
SHA2 = "cd" * 32


class ConsentProvider(FakeProvider):
    def __init__(self, offer=None, raises=False, **kw):
        super().__init__(**kw)
        self.offer = {"version": CV1, "sentence": SENTENCE, "sha256": SHA1} if offer is None else offer
        self.raises = raises
        self.contexts = []

    async def separate_consent(self, context):
        self.contexts.append(context)
        if self.raises:
            raise ConnectionError("unreachable")
        return self.offer


class _Req:
    def __init__(self):
        self.client = None
        self.headers = {}


def _consent(time_zone=TZ):
    return asyncio.run(_setup().get_registration_consent(_Req(), time_zone=time_zone))


def _post(separate=None, version=V1):
    setup = _setup()
    data = setup.SetAdminPasswordRequest(
        password=PW, confirm_password=PW, email=EMAIL, claim_code=CODE,
        registration_terms_version=version, separate_consent=separate,
    )
    return asyncio.run(setup.set_admin_password(data, _Req(), BackgroundTasks()))


def _404(fn):
    with pytest.raises(HTTPException) as ei:
        fn()
    assert ei.value.status_code == 404


def test_seam_advertises_the_separate_consent():
    assert _seam().SUPPORTS_SEPARATE_CONSENT is True


def test_no_provider_route_is_404(env):
    env()
    _404(_consent)


def test_provider_without_the_method_route_is_404(env):
    env(provider=FakeProvider())
    _404(_consent)


def test_route_answers_the_offer_with_only_ip_and_time_zone(env):
    e = env(provider=ConsentProvider())
    assert _consent() == {"show": True, "version": CV1, "sentence": SENTENCE, "sha256": SHA1}
    assert e.provider.contexts == [{"ip": IP, "time_zone": TZ}]


def test_bad_time_zone_is_sent_as_unknown(env):
    e = env(provider=ConsentProvider())
    _consent(time_zone="Europe/Berlin; DROP")
    _seam()._consent_cache.clear()  # both normalise to the same cache key
    _consent(time_zone="x" * 65)
    assert [c["time_zone"] for c in e.provider.contexts] == ["", ""]


@pytest.mark.parametrize("kw", [{"raises": True}, {"offer": {"version": "", "sentence": "s"}},
                                {"offer": {"version": CV1, "sentence": ""}},
                                {"offer": {"version": CV1, "sentence": "s" * 2001}},
                                {"offer": {"version": "v" * 101, "sentence": "s"}}])
def test_fault_or_malformed_offer_shows_no_box(env, kw):
    env(provider=ConsentProvider(**kw))
    assert _consent() == {"show": False}


def test_no_offer_shows_no_box(env):
    p = ConsentProvider()
    p.offer = None
    env(provider=p)
    assert _consent() == {"show": False}


def test_offer_is_cached_per_caller_and_asks_are_bounded_per_address(env):
    e = env(provider=ConsentProvider())
    _consent()
    _consent()
    assert len(e.provider.contexts) == 1, "same (ip, time zone) within the window: one ask"
    for i in range(20):
        _consent(time_zone=f"Zone/N{i}")
    assert len(e.provider.contexts) == _seam().CONSENT_ASKS_PER_IP


def test_route_closes_once_setup_completes(env):
    e = env(provider=ConsentProvider())
    e.db.settings["setup_completed"] = "true"
    _404(_consent)


def test_ticked_current_version_is_recorded_agreed(env):
    e = env(provider=ConsentProvider())
    assert _post({"version": CV1, "sha256": SHA1, "agreed": True, "time_zone": TZ})["success"] is True
    rec = _seam().recorded_separate_consent()
    assert rec["version"] == CV1 and rec["sha256"] == SHA1 and rec["agreed"] is True and rec["ip"] == IP
    assert rec["time_zone"] == TZ and rec["decided_at"].endswith("Z")
    assert set(rec) == {"version", "sha256", "agreed", "decided_at", "ip", "time_zone"}
    assert json.loads(e.db.settings[SETTING]) == rec


def test_unticked_is_recorded_not_agreed(env):
    env(provider=ConsentProvider())
    assert _post({"version": CV1, "sha256": SHA1, "agreed": False, "time_zone": TZ})["success"] is True
    rec = _seam().recorded_separate_consent()
    assert rec["agreed"] is False and rec["sha256"] == SHA1


@pytest.mark.parametrize("sent,offer", [
    ({"version": CV1, "sha256": SHA1}, {"version": CV2, "sentence": "s", "sha256": SHA1}),
    ({"version": CV1, "sha256": SHA2}, None),
    ({"version": CV1}, None),
], ids=["stale_version", "other_text_same_version", "no_hash_sent"])
def test_a_decision_on_text_not_offered_now_is_not_recorded_and_setup_completes(env, sent, offer):
    """Finding 1: the pair the browser showed must be the pair offered now."""
    e = env(provider=ConsentProvider(offer=offer))
    assert _post(dict(sent, agreed=True, time_zone=TZ))["success"] is True
    assert e.db.settings["setup_completed"] == "true"
    assert SETTING not in e.db.settings


def test_provider_down_at_submit_records_nothing_and_setup_completes(env):
    e = env(provider=ConsentProvider(raises=True))
    assert _post({"version": CV1, "sha256": SHA1, "agreed": True, "time_zone": TZ})["success"] is True
    assert e.db.settings["setup_completed"] == "true"
    assert SETTING not in e.db.settings


def test_offer_carries_the_texts_hash_and_a_provider_without_one_gets_the_sentences(env):
    env(provider=ConsentProvider())
    assert _consent() == {"show": True, "version": CV1, "sentence": SENTENCE, "sha256": SHA1}
    _seam()._consent_cache.clear()
    env(provider=ConsentProvider(offer={"version": CV1, "sentence": SENTENCE}))
    import hashlib
    assert _consent()["sha256"] == hashlib.sha256(SENTENCE.encode()).hexdigest()


def test_the_open_read_writes_nothing_and_its_counters_stay_bounded(env):
    """Finding 8: the unauthenticated read keeps bounded counters, no DB write."""
    e = env(provider=ConsentProvider())
    before = dict(e.db.settings)
    seam = _seam()
    for i in range(seam.CONSENT_CACHE_MAX * 3):
        asyncio.run(seam.separate_consent(f"198.51.100.{i % 250}-{i}", TZ))
    assert len(seam._consent_asks) <= seam.CONSENT_CACHE_MAX
    assert len(seam._consent_cache) <= seam.CONSENT_CACHE_MAX
    assert e.db.settings == before


def test_no_box_shown_records_nothing(env):
    e = env(provider=ConsentProvider())
    assert _post(None)["success"] is True
    assert SETTING not in e.db.settings
    assert _seam().recorded_separate_consent() is None


def test_no_provider_ignores_a_sent_decision(env):
    e = env()
    assert _post({"version": CV1, "agreed": True, "time_zone": TZ}, version=None)["success"] is True
    assert SETTING not in e.db.settings


def test_recorded_ip_is_capped_and_bad_time_zone_kept_unknown(env):
    env(provider=ConsentProvider(), ip="f" * 100)
    _post({"version": CV1, "sha256": SHA1, "agreed": True, "time_zone": "no spaces allowed"})
    rec = _seam().recorded_separate_consent()
    assert len(rec["ip"]) == 64 and rec["time_zone"] == ""


def test_a_failed_consent_write_never_fails_setup(env, monkeypatch):
    e = env(provider=ConsentProvider())
    real = e.db.set_setting

    def _set(key, value):
        if key == SETTING:
            raise RuntimeError("disk")
        real(key, value)

    monkeypatch.setattr(e.db, "set_setting", _set)
    assert _post({"version": CV1, "sha256": SHA1, "agreed": True, "time_zone": TZ})["success"] is True
    assert e.db.settings["setup_completed"] == "true"


def test_the_decision_setting_is_reserved_while_a_provider_is_registered(env):
    from services import reserved_settings
    env(provider=ConsentProvider())
    assert reserved_settings.managed_by(SETTING) is not None
    _seam().clear_provider()
    assert reserved_settings.managed_by(SETTING) is None


def test_agreed_must_be_a_real_bool():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        _setup().SetAdminPasswordRequest(password=PW, confirm_password=PW, email=EMAIL,
                                         separate_consent={"version": CV1, "agreed": "yes"})
