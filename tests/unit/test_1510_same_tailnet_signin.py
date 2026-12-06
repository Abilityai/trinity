"""abilityai/trinity-enterprise#1510 — a sign-in to the tailnet the host already starts on.

Walked on a pool spare on 2026-12-06: the person signed in, `tailscale login` printed "Success.", and at the same
moment the switch recorded join_failed, "the host went back to its starting tailnet while the link waited".

Why, from Tailscale's own code (ipn/ipnlocal/profiles.go, `SetPrefs` / `findMatchingProfiles`): `tailscale login`
switches to an empty profile and, once the sign-in completes, tailscaled REUSES any saved profile with the same
control URL and the same user OR the same node ID, deleting the duplicate. The control server keeps the machine's
node when the same machine signs in to the tailnet it is already on, so the login lands on the starting profile:
`switch --list` shows that one profile, current, now under the person's account. The login's prefs are written
over it (up.go builds them from the login's flags alone: no --ssh, no tags, accept-dns off), and the node is the
person's now, its tags gone. That is a successful sign-in to the wrong network, not a host that "went back".

The fake tailscale here models exactly that: on sign-in with SAME_TAILNET=1 the current profile becomes the
starting one, its identity the person's (no tags), its prefs the login's. Driven with the real script, started the
way the path unit starts it, through the Host harness of test_1510_tailnet_join_wait.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_1510_tailnet_join_wait import Host, _JQ, _walk_to_link  # noqa: E402
from test_ent873_caddy_upgrade import _BASH  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.skipif(_BASH is None or _JQ is None, reason="bash and jq required")]

SAME_TAILNET = "you signed in to the network this instance was already on; sign in with your own Tailscale account"
WENT_HOME = "the host went back to its starting tailnet while the link waited"

# State in $TS: `current`, `profiles` ("id tailnet"), `authurl`, `signed-in`, and per profile `who-<id>`
# (tagged | person) and `prefs-<id>` (tailscaled's prefs, as `tailscale debug prefs` prints them).
# SAME_TAILNET=1: the sign-in lands on the starting profile, as tailscaled does for a node it already knows.
# GO_HOME_S: the host is put back on its starting profile that many seconds into the wait, nobody signing in.
# PRE_NETMAP_S: once put back, tailscaled has no netmap for that many seconds (Self.UserID 0, no tags, InNetworkMap
# false), as after a tailscaled restart.
_FAKE = r'''#!/bin/bash
echo "$(date +%s.%N) tailscale $*" >> "$TS/calls"
cur=$(cat "$TS/current")
case "$1" in
  switch)
    if [ "$2" = --list ]; then
      echo "ID    Tailnet     Account"
      while read -r id net; do [ "$id" = "$cur" ] && s='*' || s=''
        [ "$(cat "$TS/who-$id" 2>/dev/null)" = person ] && acct="person@$net" || acct="tagged-devices"
        echo "$id  $net  $acct$s"; done < "$TS/profiles"
    else echo "$2" > "$TS/current"; fi ;;
  status)
    if [ -z "$cur" ]; then
      printf '{"BackendState":"NeedsLogin","AuthURL":"%s","Self":{"DNSName":""}}\n' "$(cat "$TS/authurl" 2>/dev/null)"
    else
      net=$(awk -v c="$cur" '$1==c {print $2}' "$TS/profiles")
      if [ -f "$TS/netmap-at" ] && awk -v t="$(cat "$TS/netmap-at")" -v n="$(date +%s.%N)" 'BEGIN{exit !(n<t)}'; then
        # No netmap yet (tailscaled just switched or restarted): Self carries no user and no tags.
        self='"UserID":0,"InNetworkMap":false'
      elif [ "$(cat "$TS/who-$cur")" = person ]; then self='"UserID":42,"InNetworkMap":true'
      else self='"UserID":7,"Tags":["tag:pool"],"InNetworkMap":true'; fi
      printf '{"BackendState":"Running","Self":{"DNSName":"trinity-ss-test.%s.ts.net.",%s},"CurrentTailnet":{"Name":"%s"}}\n' "$net" "$self" "$net"
    fi ;;
  debug)
    [ "$2" = prefs ] && cat "$TS/prefs-$cur" ;;
  set)
    shift; p="$TS/prefs-$cur"
    for a; do
      k="${a%%=*}"; v="${a#*=}"
      case "$k" in
        --ssh) jq --argjson v "$v" '.RunSSH=$v' "$p" > "$p.n" ;;
        --accept-dns) jq --argjson v "$v" '.CorpDNS=$v' "$p" > "$p.n" ;;
        --accept-routes) jq --argjson v "$v" '.RouteAll=$v' "$p" > "$p.n" ;;
        --shields-up) jq --argjson v "$v" '.ShieldsUp=$v' "$p" > "$p.n" ;;
        --hostname) jq --arg v "$v" '.Hostname=$v' "$p" > "$p.n" ;;
        --advertise-routes) jq --arg v "$v" '.AdvertiseRoutes=($v|split(",")|map(select(.!="")))' "$p" > "$p.n" ;;
        --advertise-exit-node) jq --argjson v "$v" '.ExitNode=$v' "$p" > "$p.n" ;;
        *) echo "set: unknown flag $k" >&2; exit 2 ;;
      esac
      mv "$p.n" "$p"
    done ;;
  login)
    : > "$TS/current"
    echo "https://login.tailscale.com/a/abc123" > "$TS/authurl"
    printf '\nTo authenticate, visit:\n\n\thttps://login.tailscale.com/a/abc123\n\n' >&2
    start=$(date +%s.%N)
    while :; do
      if [ -f "$TS/signed-in" ]; then
        rm -f "$TS/authurl"
        if [ "${SAME_TAILNET:-0}" = 1 ]; then
          echo ours > "$TS/current"; echo person > "$TS/who-ours"
          echo '{"RunSSH":false,"CorpDNS":false,"RouteAll":false,"ShieldsUp":false,"Hostname":"trinity-ss-test","AdvertiseRoutes":null,"AdvertiseTags":null}' > "$TS/prefs-ours"
        else
          echo "new owner" >> "$TS/profiles"; echo new > "$TS/current"; echo person > "$TS/who-new"; echo '{}' > "$TS/prefs-new"
        fi
        echo "Success." >&2; exit 0
      fi
      if [ -n "${GO_HOME_S:-}" ] && [ ! -f "$TS/went-home" ] && awk -v s="$start" -v n="$(date +%s.%N)" -v l="$GO_HOME_S" 'BEGIN{exit !(n-s>=l)}'; then
        [ -z "${PRE_NETMAP_S:-}" ] || awk -v n="$(date +%s.%N)" -v l="$PRE_NETMAP_S" 'BEGIN{printf "%.3f\n", n+l}' > "$TS/netmap-at"
        echo ours > "$TS/current"; rm -f "$TS/authurl"; touch "$TS/went-home"
      fi
      /bin/sleep 0.1
    done ;;
  logout) sed -i "/^$cur /d" "$TS/profiles"; : > "$TS/current" ;;
  serve)
    if [ "$2" = status ]; then if [ -f "$TS/serving" ]; then echo '{"TCP":{"443":{"HTTPS":true}}}'; else echo '{}'; fi; exit 0; fi
    if [ "$2" = --https=443 ] && [ "$3" = off ]; then rm -f "$TS/serving"; exit 0; fi
    touch "$TS/serving" ;;
esac
'''

# The spare as it starts: tagged, Tailscale SSH on, the tailnet's DNS accepted, one advertised route and an exit node.
_HOME_PREFS = {"RunSSH": True, "CorpDNS": True, "RouteAll": True, "ShieldsUp": False, "Hostname": "trinity-ss-test",
               "AdvertiseRoutes": ["10.9.0.0/24", "0.0.0.0/0", "::/0"], "AdvertiseTags": ["tag:pool"]}


@pytest.fixture()
def host_of(tmp_path):
    made = []

    def make(**env):
        h = Host(tmp_path, {k: str(v) for k, v in env.items()})
        (tmp_path / "bin" / "tailscale").write_text(_FAKE)
        (h.ts / "who-ours").write_text("tagged\n")
        (h.ts / "prefs-ours").write_text(json.dumps(_HOME_PREFS))
        made.append(h)
        return h

    yield make
    for h in made:
        h.stop()


def _calls(h: Host) -> list[str]:
    return [line.split(" ", 2)[2] for line in (h.ts / "calls").read_text().splitlines()]


def test_a_sign_in_to_the_tailnet_the_host_is_already_on_is_named_truthfully(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=60, SAME_TAILNET=1)
    _walk_to_link(h)
    time.sleep(0.5)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "join_failed", (s, err)
    # Before the fix: "the host went back to its starting tailnet while the link waited".
    assert s["reason"] == SAME_TAILNET, (s, err)
    assert "Success." in s["said"]


def test_after_it_the_host_stays_where_it_started_with_its_own_settings(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=60, SAME_TAILNET=1)
    _walk_to_link(h)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "join_failed", (s, err)
    # Still on its starting profile, never logged out of it (that would take it off the tailnet altogether).
    assert (h.ts / "current").read_text().strip() == "ours"
    assert "logout" not in _calls(h)
    # The login's prefs are put back to what the host started with: DNS, routes, the exit node, the name. Not SSH:
    # the node is a person's now and untagged, and the default policy would let that person SSH into the spare.
    prefs = json.loads((h.ts / "prefs-ours").read_text())
    assert prefs["RunSSH"] is False
    assert prefs["CorpDNS"] is True and prefs["RouteAll"] is True
    assert prefs["AdvertiseRoutes"] == ["10.9.0.0/24"] and prefs["ExitNode"] is True
    assert prefs["Hostname"] == "trinity-ss-test"


def test_the_tags_tailscale_took_are_named_since_the_host_cannot_give_them_back(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=60, SAME_TAILNET=1)
    _walk_to_link(h)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["tags_lost"] == "tag:pool", (s, err)
    assert "tag:pool" in err and "admin console" in err, err


def test_a_host_put_back_home_without_a_sign_in_still_says_it_went_back(host_of):
    """The other way onto the starting profile: nobody signed in, and the identity is still the host's own."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60, GO_HOME_S=1)
    _walk_to_link(h)
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    h.finish()
    assert s["state"] == "join_failed" and s["reason"] == WENT_HOME, s
    assert "tags_lost" not in s
    # Nothing was restored: the host's settings were never touched.
    assert not any(c.startswith("set ") for c in _calls(h))


def test_a_sign_in_to_another_tailnet_still_joins(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=60)
    _walk_to_link(h)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "joined", (s, err)


def test_a_host_put_back_home_before_its_netmap_is_not_named_a_same_network_sign_in(host_of):
    """Second read of #5016: identity() read the moment the profile is home, before tailscaled has a netmap, is
    UserID 0 and no tags — not the host's own — so a host nobody signed in on was named "same network" with
    tags_lost. The wait now follows the netmap (or the login's "Success.") before comparing who the node is."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60, GO_HOME_S=1, PRE_NETMAP_S=2, TAILNET_NETMAP_WAIT_S=10)
    _walk_to_link(h)
    s = h.poll_until(lambda s: s["state"] != "waiting", 20)
    err = h.finish()
    assert s["state"] == "join_failed" and s["reason"] == WENT_HOME, (s, err)
    assert "tags_lost" not in s, (s, err)
    assert not any(c.startswith("set ") for c in _calls(h)), err


def test_tailscale_ssh_is_left_off_while_the_node_is_a_persons_and_says_so(host_of):
    """Ruling on #5016 (the safe side): no Tailscale SSH on a node a person owns and no tag covers; the record and the
    journal say it was left off and that the pool's owner turns it on after re-tagging."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60, SAME_TAILNET=1)
    _walk_to_link(h)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert json.loads((h.ts / "prefs-ours").read_text())["RunSSH"] is False, err
    assert not any(c.startswith("set ") and "--ssh=true" in c for c in _calls(h)), _calls(h)
    assert "re-tag" in s.get("ssh_left_off", ""), (s, err)
    assert "SSH was left off" in err and "re-tag" in err, err
