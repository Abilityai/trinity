"""trinity-enterprise#1456 — the tailnet switch: an instance moves onto its owner's own tailnet.

The backend asks by writing one word into <data>/tailnet-request/request; a systemd path unit
starts scripts/deploy/tailnet-switch.sh as root, which runs tailscale and answers in
<data>/tailnet-state/state.json. start.sh installs the units and renders Caddy's loopback site for
`tailscale serve` only where TRINITY_TAILNET_SWITCH=1.

start.sh is EXECUTED with the host stubbed, via the harness in test_ent873_caddy_upgrade.py;
tailnet-switch.sh is executed against a fake `tailscale`.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent873_caddy_upgrade import _BASH, _DEPLOY, _install, _scratch

pytestmark = [pytest.mark.unit, pytest.mark.skipif(_BASH is None, reason="bash required")]

UPGRADE = ("--hosted", "--unattended")
OLD_WEB_IMAGE = {"DOCKER_PORT_OUT": ""}


def _root(tmp_path: Path) -> Path:
    """The harness's scratch install, with systemd's unit directory moved into it too and
    `install` stubbed (ownership needs root)."""
    root = _scratch(tmp_path)
    start = root / "scripts" / "deploy" / "start.sh"
    start.write_text(start.read_text().replace("/etc/systemd/system", str(root / "systemd")))
    (root / "systemd").mkdir()
    bindir = root / "bin"
    bindir.mkdir()
    (bindir / "install").write_text('#!/bin/bash\necho "install $*" >> "$CALL_LOG"\n'
                                    'for a; do last="$a"; done; mkdir -p "$last"\n')
    (bindir / "install").chmod(0o755)
    return root


def _switch(tmp_path, value: str | None, root=None):
    root = root or _root(tmp_path)
    if value is not None:
        env = (root / ".env").read_text().replace("TRINITY_TAILNET_SWITCH=1\n", "").replace(
            "TRINITY_TAILNET_SWITCH=0\n", "")
        (root / ".env").write_text(env + f"TRINITY_TAILNET_SWITCH={value}\n")
    return _install(tmp_path, *UPGRADE, env=OLD_WEB_IMAGE, root=root)


def test_unset_renders_nothing_of_the_switch_and_installs_no_unit(tmp_path):
    r = _switch(tmp_path, None)
    assert r.proc.returncode == 0, r.proc.stderr[-2000:]
    assert "18090" not in r.caddyfile and "trusted_proxies" not in r.caddyfile
    assert not list((r.root / "systemd").iterdir())
    assert "trinity-tailnet-switch" not in r.calls


def test_on_renders_the_loopback_site_and_trusts_only_it(tmp_path):
    r = _switch(tmp_path, "1")
    assert r.proc.returncode == 0, r.proc.stderr[-2000:]
    c = r.caddyfile
    assert "servers 127.0.0.1:18090 {\n        trusted_proxies static 127.0.0.1/32\n    }\n}" in c
    site = c[c.index("http://:18090 {"):]
    assert site.startswith("http://:18090 {\n    bind 127.0.0.1\n")
    assert "reverse_proxy 127.0.0.1:" in site.split("import ")[0]
    assert c.count("trusted_proxies") == 1


def test_on_installs_the_units_pointing_at_this_install(tmp_path):
    r = _switch(tmp_path, "1")
    path = (r.root / "systemd" / "trinity-tailnet-switch.path").read_text()
    service = (r.root / "systemd" / "trinity-tailnet-switch.service").read_text()
    data = r.root / "trinity-data"
    assert f"PathExists={data}/tailnet-request/request" in path
    assert f'ExecStart="{r.root}/scripts/deploy/tailnet-switch.sh" "{data}"' in service
    assert "Type=oneshot" in service and "TimeoutStartSec=110min" in service
    assert "systemctl enable --now trinity-tailnet-switch.path" in r.calls
    assert f"install -d -o 1000 -g 1000 -m 0755 {data}/tailnet-request" in r.calls
    assert f"install -d -o root -g root -m 0755 {data}/tailnet-state" in r.calls


def test_a_render_with_the_switch_reads_as_trinitys_own_on_the_next_upgrade(tmp_path):
    first = _switch(tmp_path, "1")
    assert first.proc.returncode == 0
    (first.root / "etc-caddy" / "Caddyfile.trinity-sha256").unlink()   # a pre-#4149 host: the line check
    again = _switch(tmp_path, "1", root=first.root)
    assert again.proc.returncode == 0, again.proc.stderr[-2000:]
    assert "has been edited since Trinity wrote it" not in again.proc.stderr


def test_turning_it_off_removes_the_units_and_the_site(tmp_path):
    first = _switch(tmp_path, "1")
    off = _switch(tmp_path, "0", root=first.root)
    assert off.proc.returncode == 0, off.proc.stderr[-2000:]
    assert not (off.root / "systemd" / "trinity-tailnet-switch.path").exists()
    assert not (off.root / "systemd" / "trinity-tailnet-switch.service").exists()
    assert "18090" not in off.caddyfile


# -- tailnet-switch.sh ---------------------------------------------------------------------------

_JQ = shutil.which("jq")

# A fake tailscale: profiles in $TS/profiles ("id tailnet" per line), the current one in $TS/current.
# `login` adds a profile and makes it current; it prints a login link, then succeeds unless
# LOGIN_UNUSED=1 (the owner never used the link).
_FAKE_TAILSCALE = r'''#!/bin/bash
echo "tailscale $*" >> "$TS/calls"
cur=$(cat "$TS/current")
case "$1" in
  switch)
    if [ "$2" = --list ]; then
      echo "ID    Tailnet     Account"
      while read -r id net; do [ "$id" = "$cur" ] && s='*' || s=''; echo "$id  $net  host.$net$s"; done < "$TS/profiles"
    else echo "$2" > "$TS/current"; fi ;;
  status)
    net=$(awk -v c="$cur" '$1==c {print $2}' "$TS/profiles")
    st=Running; [ -f "$TS/loggedout-$cur" ] && st=NeedsLogin
    # KEY_EXPIRY=<iso>: the node key expires then (ent#1537); unset, it does not expire (no field).
    ke=""; [ -n "${KEY_EXPIRY:-}" ] && ke=",\"KeyExpiry\":\"$KEY_EXPIRY\""
    # ent#1548: STATE=<state.json>: every answer the host has written so far, one line each, read at each status.
    if [ -n "${STATE:-}" ] && [ -f "$STATE" ]; then jq -c . "$STATE" >> "$TS/states"; fi
    # HTTPS_ON_AFTER=<n>: the owner switches HTTPS certificates on once serve has refused and n more statuses passed.
    if [ -n "${HTTPS_ON_AFTER:-}" ] && [ -f "$TS/refused" ]; then
      n=$(( $(cat "$TS/after" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$TS/after"
      [ "$n" -ge "$HTTPS_ON_AFTER" ] && touch "$TS/https-on"; fi
    caps=""; [ -f "$TS/https-on" ] && caps=',"CapMap":{"https":null}'
    printf '{"BackendState":"%s","Self":{"DNSName":"trinity-ss-test.%s.ts.net."%s%s},"CurrentTailnet":{"Name":"%s"}}\n' "$st" "$net" "$ke" "$caps" "$net" ;;
  login)
    grep -q "^new " "$TS/profiles" || echo "new owner" >> "$TS/profiles"; echo new > "$TS/current"; rm -f "$TS/loggedout-new"
    # SWAP=<data dir>: the backend moves tailnet-state aside and links it elsewhere mid-join.
    if [ -n "${SWAP:-}" ]; then mv "$SWAP/tailnet-state" "$SWAP/moved"; mkdir -p "$SWAP/../other"
      ln -s "$SWAP/../other" "$SWAP/tailnet-state"; fi
    echo "To authenticate, visit:"; echo; echo "	https://login.tailscale.com/a/abc123"
    # LEAVE_DURING=<request file>: the owner presses "stay public" while the link waits.
    if [ -n "${LEAVE_DURING:-}" ]; then echo leave > "$LEAVE_DURING"; exec /bin/sleep 30; fi
    # SHOWN_DURING=<request file>: the instance hands the link out while it waits (ent#1548).
    if [ -n "${SHOWN_DURING:-}" ]; then ( /bin/sleep 2; echo shown > "$SHOWN_DURING" ) & fi
    if [ "${LOGIN_UNUSED:-0}" = 1 ]; then touch "$TS/loggedout-new"; exit 1; fi ;;
  logout) touch "$TS/loggedout-$cur" ;;
  serve)
    # ent#1505: `serve status --json` answers what is served; SERVE_HTTPS_OFF=1 is a tailnet that does not
    # allow HTTPS certificates: serve prints why and the link, then exits (or waits, SERVE_BLOCKS=1).
    if [ "$2" = status ]; then if [ -f "$TS/serving" ]; then echo '{"TCP":{"443":{"HTTPS":true}}}'; else echo '{}'; fi; exit 0; fi
    if [ "$2" = --https=443 ] && [ "$3" = off ]; then rm -f "$TS/serving"; exit 0; fi
    if [ "${SERVE_HTTPS_OFF:-0}" = 1 ] && [ ! -f "$TS/https-on" ]; then
      touch "$TS/refused"
      # LEAVE_ON_REFUSAL=<request file>: the owner presses "stay public" once told to switch HTTPS on (ent#1548).
      if [ -n "${LEAVE_ON_REFUSAL:-}" ]; then echo leave > "$LEAVE_ON_REFUSAL"; fi
      printf '\nServe is not enabled on your tailnet.\nTo enable, visit:\n\n         https://login.tailscale.com/f/serve?node=nAbC123\n\n'
      if [ "${SERVE_BLOCKS:-0}" = 1 ]; then exec /bin/sleep 30; fi
      exit 0
    fi
    # SERVE_SAYS=<text>: serve prints <text> and fails (validation FBfb8ZVj765B: any wording, with or without a URL).
    if [ -n "${SERVE_SAYS:-}" ]; then printf '%s\n' "$SERVE_SAYS"; exit 1; fi
    touch "$TS/serving" ;;
esac
'''


def _switch_run(tmp_path, verb, env=None, home=None, request_is_link=False, folder_is_link=False,
                no_tailscale=False):
    ts = tmp_path / "ts"
    ts.mkdir(exist_ok=True)
    if not (ts / "profiles").exists():
        (ts / "profiles").write_text("ours ability.ai\n")
        (ts / "current").write_text("ours\n")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if no_tailscale:
        (bindir / "tailscale").unlink(missing_ok=True)
    else:
        (bindir / "tailscale").write_text(_FAKE_TAILSCALE)
    (bindir / "sleep").write_text("#!/bin/bash\n:\n")
    (bindir / "install").write_text('#!/bin/bash\nfor a; do last="$a"; done; mkdir -p "$last"\n')
    for f in bindir.iterdir():
        f.chmod(0o755)
    script = tmp_path / "tailnet-switch.sh"
    script.write_text((_DEPLOY / "tailnet-switch.sh").read_text().replace(
        "/var/lib/trinity-tailnet-switch", str(tmp_path / "varlib")))
    data = tmp_path / "data"
    if folder_is_link:
        (tmp_path / "target").mkdir(exist_ok=True)
        (tmp_path / "target" / "request").write_text(verb + "\n")
        data.mkdir(exist_ok=True)
        (data / "tailnet-request").symlink_to(tmp_path / "target")
    else:
        (data / "tailnet-request").mkdir(parents=True, exist_ok=True)
    req = data / "tailnet-request" / "request"
    if folder_is_link:
        pass
    elif request_is_link:
        (tmp_path / "elsewhere").write_text("join\n")
        req.symlink_to(tmp_path / "elsewhere")
    else:
        req.write_text(verb + "\n")
    path = f"{bindir}:{os.path.dirname(_JQ or '/usr/bin/jq')}:/usr/bin:/bin" if no_tailscale \
        else f"{bindir}:{os.environ['PATH']}"
    full = {"PATH": path, "TS": str(ts), **(env or {})}
    proc = subprocess.run([_BASH, str(script), str(data)], capture_output=True, text=True, env=full, timeout=30)
    state_file = data / "tailnet-state" / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else None
    return proc, state, ts


needs_jq = pytest.mark.skipif(_JQ is None, reason="jq required")


@needs_jq
def test_join_shows_the_link_then_serves_on_the_owners_tailnet(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join")
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "joined" and state["tailnet"] == "owner"
    assert state["url"] == "https://trinity-ss-test.owner.ts.net"
    calls = (ts / "calls").read_text()
    assert "tailscale login --hostname=trinity-ss-test --accept-dns=false --timeout=3600s" in calls   # two windows: a `shown` may restart it (ent#1548)
    assert "tailscale serve --bg --https=443 http://127.0.0.1:18090" in calls
    assert (tmp_path / "varlib" / "home-profile").read_text().strip() == "ours"
    assert not (tmp_path / "data" / "tailnet-request" / "request").exists()


@needs_jq
def test_an_unused_link_switches_back_to_our_tailnet(tmp_path):
    # The host follows tailscaled to the end of the window, whatever the login CLI does (trinity-enterprise#1510).
    proc, state, ts = _switch_run(tmp_path, "join", env={"LOGIN_UNUSED": "1", "TAILNET_LOGIN_WAIT_S": "2"})
    assert state["state"] == "join_failed"
    assert (ts / "current").read_text().strip() == "ours"
    assert "serve --bg" not in (ts / "calls").read_text()


@needs_jq
def test_leave_returns_to_our_tailnet(tmp_path):
    _switch_run(tmp_path, "join")
    proc, state, ts = _switch_run(tmp_path, "leave")
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "left"
    assert (ts / "current").read_text().strip() == "ours"
    calls = (ts / "calls").read_text()
    assert "tailscale serve --https=443 off" in calls and "tailscale logout" in calls


@needs_jq
def test_a_second_join_while_away_is_refused(tmp_path):
    _switch_run(tmp_path, "join")
    proc, state, ts = _switch_run(tmp_path, "join")
    assert state["state"] == "error" and "leave first" in state["reason"]


@needs_jq
def test_anything_but_join_or_leave_does_nothing(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "reboot")
    assert state["state"] == "error" and state["reason"] == "unknown request"
    assert "login" not in (ts / "calls").read_text() if (ts / "calls").exists() else True


@needs_jq
def test_a_request_that_is_a_link_is_never_read_and_is_answered(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join", request_is_link=True)
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "error" and "link" in state["reason"]
    assert not (ts / "calls").exists() or "login" not in (ts / "calls").read_text()
    assert (tmp_path / "elsewhere").read_text() == "join\n"
    assert not (tmp_path / "data" / "tailnet-request" / "request").is_symlink()


@needs_jq
def test_a_request_folder_that_is_a_link_is_removed_and_answered(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join", folder_is_link=True)
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "error" and "link" in state["reason"]
    assert not (tmp_path / "data" / "tailnet-request").exists()     # the path unit cannot loop on it
    assert (tmp_path / "target" / "request").read_text() == "join\n"  # nothing read or removed through it
    assert not (ts / "calls").exists() or "login" not in (ts / "calls").read_text()


@needs_jq
def test_a_state_folder_swapped_mid_join_never_redirects_the_write(tmp_path):
    data = tmp_path / "data"
    proc, state, ts = _switch_run(tmp_path, "join", env={"SWAP": str(data)})
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "other" / "state.json").exists()
    assert json.loads((data / "moved" / "state.json").read_text())["state"] == "joined"


@needs_jq
def test_a_host_without_tailscale_answers_and_drops_the_request(tmp_path):
    if shutil.which("tailscale", path=f"{os.path.dirname(_JQ)}:/usr/bin:/bin"):
        pytest.skip("this machine has tailscale on the system path")
    proc, state, ts = _switch_run(tmp_path, "join", no_tailscale=True)
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "error" and "not installed" in state["reason"]
    assert not (tmp_path / "data" / "tailnet-request" / "request").exists()


# -- a person is never left stuck (abilityai/trinity-enterprise#1505) -------------------------------

@needs_jq
@pytest.mark.parametrize("blocks", ["0", "1"])
def test_a_tailnet_without_https_certificates_says_what_tailscale_said_and_goes_back(tmp_path, blocks):
    """`serve` prints why and a link to turn HTTPS certificates on, then exits or waits. Nothing it
    printed is thrown away, nothing claims to be joined. Since ent#1548 the host first stays and waits for the
    setting (`needs_https`); never switched on in the window, it is back on its starting profile, so the
    owner can ask for a new link."""
    proc, state, ts = _switch_run(tmp_path, "join", env={"SERVE_HTTPS_OFF": "1", "SERVE_BLOCKS": blocks,
                                                          "TAILNET_SERVE_WAIT_S": "2", "TAILNET_LOGIN_WAIT_S": "2"})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "join_failed", state
    assert state["fix"] == "https_certificates"
    assert state["fix_url"] == "https://login.tailscale.com/f/serve?node=nAbC123"
    assert state["reason"] == "this tailnet does not allow HTTPS certificates"
    assert "Serve is not enabled on your tailnet." in state["said"]
    assert "https://login.tailscale.com/f/serve?node=nAbC123" in state["said"]
    assert (ts / "current").read_text().strip() == "ours"
    # and a new link can be asked for: the next join is not refused as "already on another tailnet"
    proc, state, ts = _switch_run(tmp_path, "join")
    assert state["state"] == "joined", state


@needs_jq
@pytest.mark.parametrize("said, https", [
    # Tailscale's own wording (its CLI prints the control server's text and the /f/serve link; the cert
    # path errors "your Tailscale account does not support getting TLS certs").
    ("Serve is not enabled on your tailnet.\nTo enable, visit:\n\n  https://login.tailscale.com/f/serve?node=n1", True),
    ("To enable, visit:\n  https://login.tailscale.com/f/serve?node=n1", True),
    ("error: your Tailscale account does not support getting TLS certs", True),
    # Anything else that merely carries a URL, or says https, is not the HTTPS-certificates setting.
    ("error: listener failed; see https://tailscale.com/kb/1242/tailscale-serve", False),
    ("error: failed to set https handler: connection refused", False),
])
def test_the_https_fix_is_matched_on_tailscales_own_wording_not_on_the_word_https(tmp_path, said, https):
    proc, state, ts = _switch_run(tmp_path, "join", env={"SERVE_SAYS": said, "TAILNET_SERVE_WAIT_S": "2",
                                                          "TAILNET_LOGIN_WAIT_S": "2"})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "join_failed", state
    assert ("fix" in state) is https, state
    assert state["reason"] == ("this tailnet does not allow HTTPS certificates" if https
                               else "tailscale could not serve this instance on the tailnet")
    assert (ts / "current").read_text().strip() == "ours"


# -- HTTPS certificates switched on after the sign-in, and the link's window (trinity-enterprise#1548) ------
# Tailscale's own serve, on a tailnet with HTTPS certificates off, prints the link to the setting and then waits
# for the node's `https` capability or exits (cmd/tailscale/cli/serve_v2.go, enableFeatureInteractive): the node
# stays on the owner's tailnet. So the host stays too, and serves once the setting is on, with no second sign-in.

def _states(ts):
    p = ts / "states"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


@needs_jq
@pytest.mark.parametrize("blocks", ["0", "1"])
def test_https_switched_on_after_the_sign_in_serves_without_a_second_sign_in(tmp_path, blocks):
    data_state = tmp_path / "data" / "tailnet-state" / "state.json"
    proc, state, ts = _switch_run(tmp_path, "join", env={
        "SERVE_HTTPS_OFF": "1", "SERVE_BLOCKS": blocks, "HTTPS_ON_AFTER": "3", "STATE": str(data_state),
        "TAILNET_SERVE_WAIT_S": "5", "TAILNET_LOGIN_WAIT_S": "20"})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "joined", state
    assert state["url"] == "https://trinity-ss-test.owner.ts.net"
    calls = (ts / "calls").read_text()
    assert calls.count("tailscale login") == 1
    assert "tailscale logout" not in calls and "tailscale switch ours" not in calls
    assert calls.count("serve --bg --https=443") == 2
    waited = [s for s in _states(ts) if s["state"] == "needs_https"]
    assert waited, _states(ts)
    assert waited[0]["fix"] == "https_certificates"
    assert waited[0]["fix_url"] == "https://login.tailscale.com/f/serve?node=nAbC123"
    assert waited[0]["url"] == "https://trinity-ss-test.owner.ts.net" and waited[0]["expires_at"]


@needs_jq
def test_a_leave_while_waiting_for_https_goes_back_at_once(tmp_path):
    req = tmp_path / "data" / "tailnet-request" / "request"
    proc, state, ts = _switch_run(tmp_path, "join", env={
        "SERVE_HTTPS_OFF": "1", "LEAVE_ON_REFUSAL": str(req), "TAILNET_LOGIN_WAIT_S": "20"})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "left", state
    assert (ts / "current").read_text().strip() == "ours"


@needs_jq
def test_a_link_shown_while_it_waits_gets_its_window_from_then_with_the_same_issue(tmp_path):
    req = tmp_path / "data" / "tailnet-request" / "request"
    data_state = tmp_path / "data" / "tailnet-state" / "state.json"
    proc, state, ts = _switch_run(tmp_path, "join", env={
        "LOGIN_UNUSED": "1", "SHOWN_DURING": str(req), "STATE": str(data_state), "TAILNET_LOGIN_WAIT_S": "3"})
    assert proc.returncode == 0, proc.stderr
    waits = [s for s in _states(ts) if s["state"] == "waiting"]
    ends = sorted({s["expires_at"] for s in waits})
    assert len(ends) == 2, waits                       # the first window, then one from when it was shown
    assert len({s["issued_at"] for s in waits}) == 1   # the same link, so the instance still knows it as handed out
    assert len({s["login_url"] for s in waits}) == 1
    assert "the link was shown" in proc.stderr
    assert not req.exists()


@needs_jq
@pytest.mark.parametrize("before", ["joined", "none"])
def test_a_stray_shown_with_no_wait_running_writes_nothing(tmp_path, before):
    """The instance writes `shown` whenever the link is read (ent#1548). With no wait running to take it (after a
    restart, or during the settle wait) a fresh run gets it: it must leave the host's answer as it was."""
    state_file = tmp_path / "data" / "tailnet-state" / "state.json"
    if before == "joined":
        _switch_run(tmp_path, "join")
        first = state_file.read_bytes()
    proc, state, ts = _switch_run(tmp_path, "shown")
    assert proc.returncode == 0, proc.stderr
    if before == "joined":
        assert state_file.read_bytes() == first, state
    else:
        assert state is None
    assert not (tmp_path / "data" / "tailnet-request" / "request").exists()


def _cut_short(tmp_path, last: dict):
    """A host that restarted inside a join: on the person's profile (`new`), home kept, the last answer a wait."""
    ts = tmp_path / "ts"
    ts.mkdir()
    (ts / "profiles").write_text("ours ability.ai\nnew owner\n")
    (ts / "current").write_text("new\n")
    (tmp_path / "varlib").mkdir()
    (tmp_path / "varlib" / "home-profile").write_text("ours\n")
    st = tmp_path / "data" / "tailnet-state"
    st.mkdir(parents=True)
    (st / "state.json").write_text(json.dumps({"at": "2026-12-07T10:00:00Z", **last}))


@needs_jq
@pytest.mark.parametrize("last", [
    {"state": "needs_https", "reason": "this tailnet does not allow HTTPS certificates", "expires_at": "2026-12-07T10:30:00Z"},
    {"state": "waiting", "login_url": "https://login.tailscale.com/a/old", "expires_at": "2026-12-07T10:30:00Z"},
])
def test_a_join_after_a_restart_cut_a_wait_short_goes_home_first(tmp_path, last):
    """A host restart during a wait leaves the host on the person's tailnet and the last answer a wait. Asking for
    a new link then goes home first and starts over, never "already on another tailnet"."""
    _cut_short(tmp_path, last)
    proc, state, ts = _switch_run(tmp_path, "join")
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "joined", state
    calls = (ts / "calls").read_text().splitlines()
    home_at = calls.index("tailscale switch ours")
    assert "tailscale logout" in calls[:home_at]
    assert home_at < next(i for i, c in enumerate(calls) if c.startswith("tailscale login"))
    assert "a wait cut short" in proc.stderr


@needs_jq
def test_a_join_while_away_and_joined_is_still_refused(tmp_path):
    _cut_short(tmp_path, {"state": "joined", "tailnet": "owner"})
    proc, state, ts = _switch_run(tmp_path, "join")
    assert state["state"] == "error" and "leave first" in state["reason"]
    assert (ts / "current").read_text().strip() == "new"


def test_the_panel_reads_the_reasons_this_script_writes():
    """Source-text pin across two languages: the panel's words (src/frontend/src/utils/privateAccess.js,
    driven by privateAccess1420.mount.spec.js) depend on these exact reasons, and nothing else joins them."""
    script = (_DEPLOY / "tailnet-switch.sh").read_text()
    panel = (_DEPLOY.parents[1] / "src/frontend/src/utils/privateAccess.js").read_text()
    for reason in ("the login link was not used in time", "tailscale gave no login link",
                   "tailscale could not serve this instance on the tailnet",
                   "the sign-in went through but tailscale did not start on the new tailnet in time"):
        assert f'--arg reason "{reason}"' in script
        assert f"'{reason}'" in panel


@needs_jq
def test_a_leave_asked_while_the_link_waits_goes_back_at_once(tmp_path):
    req = tmp_path / "data" / "tailnet-request" / "request"
    proc, state, ts = _switch_run(tmp_path, "join", env={"LEAVE_DURING": str(req)})
    assert proc.returncode == 0, proc.stderr
    assert state["state"] == "left"
    assert (ts / "current").read_text().strip() == "ours"
    assert "serve --bg" not in (ts / "calls").read_text()
    assert not req.exists()


@needs_jq
def test_joined_only_once_serve_really_serves(tmp_path):
    proc, state, ts = _switch_run(tmp_path, "join")
    assert state["state"] == "joined"
    assert "tailscale serve status --json" in (ts / "calls").read_text()


# -- tailnet_switch_ask: the one question at provision time ------------------------------------

def _ask(tmp_path, dotenv: str, answer: str = "", unattended: str = "0"):
    import re
    src = (_DEPLOY / "start.sh").read_text()

    def extract(func):
        m = re.search(rf"^{func}\(\) \{{\n?.*?^\}}$|^{func}\(\) \{{.*\}}$", src, re.MULTILINE | re.DOTALL)
        assert m, func
        return m.group(0)

    (tmp_path / ".env").write_text(dotenv)
    script = "\n".join([f". '{_DEPLOY / 'env-file.sh'}'", extract("env_value"), extract("tailnet_switch_ask"),
                        f"UNATTENDED={unattended}", "tailnet_switch_ask"])
    r = subprocess.run([_BASH, "-c", script], cwd=tmp_path, input=answer, capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    return (tmp_path / ".env").read_text(), r.stdout


@pytest.mark.parametrize("answer,value", [("y\n", "1"), ("yes\n", "1"), ("n\n", "0"), ("\n", "0"), ("maybe\n", "0")])
def test_the_question_writes_one_or_zero(tmp_path, answer, value):
    dot, out = _ask(tmp_path, "", answer)
    assert "tailnet switch" in out
    assert f"TRINITY_TAILNET_SWITCH={value}" in dot


def test_unattended_is_never_asked_and_writes_nothing(tmp_path):
    dot, out = _ask(tmp_path, "", "y\n", unattended="1")
    assert out == "" and "TRINITY_TAILNET_SWITCH" not in dot


@pytest.mark.parametrize("prior", ["0", "1"])
def test_an_answer_already_given_is_not_asked_again(tmp_path, prior):
    dot, out = _ask(tmp_path, f"TRINITY_TAILNET_SWITCH={prior}\n", "y\n" if prior == "0" else "n\n")
    assert out == "" and dot == f"TRINITY_TAILNET_SWITCH={prior}\n"
