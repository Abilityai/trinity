"""abilityai/trinity-enterprise#1537 — the host's Tailscale key expiry, read by the switch.

The host signs in to its owner's tailnet interactively, so its node key expires on that tailnet's
schedule (180 days by default; a tailnet admin can set 1-180 days, or turn expiry off for this
machine in the admin console). The switch writes the expiry into its `joined` answer
(`key_expiry`: Tailscale's `Self.KeyExpiry`, "" when the key does not expire), and a `check`
request writes the `joined` answer again with what Tailscale says now, changing nothing on the host,
so the panel sees an expiry turned off. tailnet-switch.sh is executed against the fake `tailscale`.
"""
from __future__ import annotations

import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_1456_tailnet_switch import _switch_run, needs_jq  # noqa: E402

import pytest  # noqa: E402

pytestmark = [pytest.mark.unit]

SOON = "2027-06-01T09:00:00Z"


@needs_jq
def test_joined_carries_the_key_expiry(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join", env={"KEY_EXPIRY": SOON})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "joined" and state["key_expiry"] == SOON


@needs_jq
def test_joined_with_a_key_that_does_not_expire_says_so(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join")
    assert state["state"] == "joined" and state["key_expiry"] == ""


@needs_jq
def test_check_rereads_the_expiry_and_changes_nothing_on_the_host(tmp_path):
    _switch_run(tmp_path, "join", env={"KEY_EXPIRY": SOON})
    (tmp_path / "ts" / "calls").write_text("")
    proc, state, ts = _switch_run(tmp_path, "check")          # the admin turned expiry off
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "joined" and state["key_expiry"] == ""
    assert state["url"] == "https://trinity-ss-test.owner.ts.net" and state["tailnet"] == "owner"
    calls = (ts / "calls").read_text()
    for verb in ("login", "logout", "serve --bg", "serve --https=443 off", "switch ours"):
        assert f"tailscale {verb}" not in calls
    assert (ts / "current").read_text().strip() == "new"
    assert not (tmp_path / "data" / "tailnet-request" / "request").exists()


@needs_jq
def test_check_off_the_owners_tailnet_leaves_the_answer_as_it_was(tmp_path):
    _switch_run(tmp_path, "join")
    _switch_run(tmp_path, "leave")
    proc, state, ts = _switch_run(tmp_path, "check", env={"KEY_EXPIRY": SOON})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "left"


@needs_jq
def test_check_with_the_key_already_expired_leaves_the_last_answer(tmp_path):
    _switch_run(tmp_path, "join", env={"KEY_EXPIRY": SOON})
    (tmp_path / "ts" / "loggedout-new").touch()                 # tailscaled: NeedsLogin
    proc, state, ts = _switch_run(tmp_path, "check")
    assert state["state"] == "joined" and state["key_expiry"] == SOON
