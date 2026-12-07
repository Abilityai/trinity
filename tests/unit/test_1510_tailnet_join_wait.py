"""abilityai/trinity-enterprise#1510 — a sign-in link the panel says works for 30 minutes is waited on for 30 minutes.

On a pool host the join ended one to two minutes after the link was issued, within seconds of the person
using it, as "the login link was not used in time". The script waited on the `tailscale login` process; the
only writer of that reason runs after that process ended. But the CLI only watches a login tailscaled runs:
it can end while tailscaled still waits on the link, and the link still works.

Driven here with the real script, started the way the path unit starts it (when a request appears, never a
second time while it runs), against a fake `tailscale` that WAITS like the real one: `login` switches to an
empty profile (absent from `switch --list` until the login finishes), prints the link, and finishes only when
the person signs in; `status --json` says NeedsLogin with the link meanwhile. The backend's side is what it
writes and reads: a `join` request written whole and moved into place, then reads of state.json while the
panel shows the link and polls every few seconds. Timings are the walk's, scaled down: the link out, shown,
the CLI ending at the moment it ended on the host, the person signing in after that.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent873_caddy_upgrade import _BASH, _DEPLOY

_JQ = shutil.which("jq")
pytestmark = [pytest.mark.unit, pytest.mark.skipif(_BASH is None or _JQ is None, reason="bash and jq required")]

LINK = "https://login.tailscale.com/a/abc123"

# The script's clock (#4989). The window is `deadline=$((SECONDS + N))` and ends at `[ "$SECONDS" -ge "$deadline" ]`.
# Bash's `$SECONDS` counts whole wall-clock seconds, so a window of N ends at floor(t) + N, where t is the wall time
# the deadline was taken: it lasts between N - 1 and N seconds. A lower bound on a window is therefore N - 1, and a
# window plus its grace on the same clock is N + G - 1 (the grace is taken on a whole second too, so the two
# truncations do not add). A sign-in "in the last seconds" is timed from that deadline, never from when the test
# started: Host writes the wall time the deadline was taken to $TS/deadline-taken.
_DEADLINE_LINE = "    local deadline=$((SECONDS + LOGIN_WAIT_S))\n"

# A tailscale that waits. State in $TS: `current` (the profile id, empty while on login's new empty profile),
# `profiles` ("id tailnet" per line, saved profiles only), `authurl` (tailscaled's pending link), `signed-in`
# (the person used the link), `backend` (a BackendState tailscaled reports, without a link, after the CLI ended
# with AFTER_CLI_STATE set; the link itself still works). STARTING_S: once the person signs in, the new profile is
# saved at once but tailscaled says Starting for that many seconds before Running. CLI_ENDS_S: the login CLI ends that many seconds after printing the link, with
# an error, as it ended on the pool host; tailscaled keeps waiting unless LINK_DIES=1.
_FAKE = r'''#!/bin/bash
echo "$(date +%s.%N) tailscale $*" >> "$TS/calls"
# tailscaled finishes a login when the person uses the link, whether or not a CLI still watches it.
if [ -f "$TS/signed-in" ] && [ -z "$(cat "$TS/current")" ] && [ -f "$TS/authurl" ]; then
  echo "new owner" >> "$TS/profiles"; echo new > "$TS/current"; rm -f "$TS/authurl" "$TS/backend"
  [ -n "${STARTING_S:-}" ] && awk -v n="$(date +%s.%N)" -v d="$STARTING_S" 'BEGIN{printf "%.3f\n", n+d}' > "$TS/starting-until"
fi
cur=$(cat "$TS/current")
case "$1" in
  switch)
    if [ "$2" = --list ]; then
      echo "ID    Tailnet     Account"
      while read -r id net; do [ "$id" = "$cur" ] && s='*' || s=''; echo "$id  $net  host.$net$s"; done < "$TS/profiles"
    else echo "$2" > "$TS/current"; fi ;;
  status)
    if [ -z "$cur" ] && [ -f "$TS/backend" ]; then
      printf '{"BackendState":"%s","AuthURL":"","Self":{"DNSName":""}}\n' "$(cat "$TS/backend")"
    elif [ -z "$cur" ]; then
      printf '{"BackendState":"NeedsLogin","AuthURL":"%s","Self":{"DNSName":""}}\n' "$(cat "$TS/authurl" 2>/dev/null)"
    elif [ "$cur" = new ] && [ -f "$TS/starting-until" ] && awk -v u="$(cat "$TS/starting-until")" -v n="$(date +%s.%N)" 'BEGIN{exit !(n<u)}'; then
      printf '{"BackendState":"Starting","AuthURL":"","Self":{"DNSName":""}}\n'
    else
      net=$(awk -v c="$cur" '$1==c {print $2}' "$TS/profiles")
      printf '{"BackendState":"Running","Self":{"DNSName":"trinity-ss-test.%s.ts.net."},"CurrentTailnet":{"Name":"%s"}}\n' "$net" "$net"
    fi ;;
  login)
    : > "$TS/current"                       # SwitchToEmptyProfile
    echo "https://login.tailscale.com/a/abc123" > "$TS/authurl"
    printf '\nTo authenticate, visit:\n\n\thttps://login.tailscale.com/a/abc123\n\n' >&2
    start=$(date +%s.%N)
    while :; do
      if [ -f "$TS/signed-in" ]; then
        if [ -f "$TS/authurl" ]; then
          echo "new owner" >> "$TS/profiles"; echo new > "$TS/current"; rm -f "$TS/authurl"
          [ -n "${STARTING_S:-}" ] && awk -v n="$(date +%s.%N)" -v d="$STARTING_S" 'BEGIN{printf "%.3f\n", n+d}' > "$TS/starting-until"
        fi
        echo "Success." >&2; exit 0
      fi
      if [ -n "${CLI_ENDS_S:-}" ] && awk -v s="$start" -v n="$(date +%s.%N)" -v l="$CLI_ENDS_S" 'BEGIN{exit !(n-s>=l)}'; then
        [ "${LINK_DIES:-0}" = 1 ] && rm -f "$TS/authurl"
        [ -n "${AFTER_CLI_STATE:-}" ] && echo "$AFTER_CLI_STATE" > "$TS/backend"
        echo "backend error: the IPN bus closed" >&2; exit 1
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


class Host:
    """The host: the switch script as the path unit runs it, over a fake tailscale that waits.

    The copy of the script is rewritten in three test-only ways, none of which changes what it decides: its state
    dir points into tmp_path; the wall time is written to $TS/deadline-taken just before the deadline is taken (read
    first, so floor(written) + N is never later than the deadline); with `fast_link` the link loop polls every
    0.05 s instead of every second (the link is read on its first try, as it was on CI); with `deadline_at` the
    script waits until the end ("end", a wall fraction of .90 or more) or the start ("start", below .10) of a wall
    second before it takes the deadline, so a test can pin both ends of the whole-second clock."""

    def __init__(self, tmp_path: Path, env: dict, deadline_at: str | None = None, fast_link: bool = False):
        self.tmp = tmp_path
        self.ts = tmp_path / "ts"
        self.ts.mkdir()
        (self.ts / "profiles").write_text("ours ability.ai\n")
        (self.ts / "current").write_text("ours\n")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        (bindir / "tailscale").write_text(_FAKE)
        (bindir / "install").write_text('#!/bin/bash\nfor a; do last="$a"; done; mkdir -p "$last"\n')
        for f in bindir.iterdir():
            f.chmod(0o755)
        self.script = tmp_path / "tailnet-switch.sh"
        src = (_DEPLOY / "tailnet-switch.sh").read_text().replace(
            "/var/lib/trinity-tailnet-switch", str(tmp_path / "varlib"))
        assert src.count(_DEADLINE_LINE) == 1, "the script's deadline line moved: update _DEADLINE_LINE"
        pin = {
            None: "",
            "end": "    while (( 10#${EPOCHREALTIME#*.} < 900000 )); do sleep 0.01; done\n",
            "start": "    while (( 10#${EPOCHREALTIME#*.} >= 100000 )); do sleep 0.01; done\n",
        }[deadline_at]
        src = src.replace(_DEADLINE_LINE, pin + '    _taken="${EPOCHREALTIME:-$(date +%s.%N)}"\n' + _DEADLINE_LINE
                          + '    echo "$_taken" > "$TS/deadline-taken"\n')
        if fast_link:
            link_wait = '        [ -n "$url" ] && break\n        sleep 1\n'
            assert src.count(link_wait) == 1, "the script's link loop moved"
            src = src.replace(link_wait, '        [ -n "$url" ] && break\n        sleep 0.05\n')
        self.script.write_text(src)
        self.window_s = int(env.get("TAILNET_LOGIN_WAIT_S", 1800))
        self.data = tmp_path / "data"
        (self.data / "tailnet-request").mkdir(parents=True)
        self.env = {"PATH": f"{bindir}:{os.environ['PATH']}", "TS": str(self.ts), "TAILNET_POLL_S": "0.2", **env}
        self.runs: list[subprocess.Popen] = []
        self._stop = threading.Event()
        self._unit = threading.Thread(target=self._path_unit, daemon=True)
        self._unit.start()

    def _path_unit(self):
        """PathExists=<data>/tailnet-request/request: start the service when the request is there and the
        service is not already running (a oneshot that is activating takes no second start)."""
        req = self.data / "tailnet-request" / "request"
        while not self._stop.is_set():
            busy = self.runs and self.runs[-1].poll() is None
            if req.exists() and not busy:
                self.runs.append(subprocess.Popen([_BASH, str(self.script), str(self.data)], env=self.env,
                                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            time.sleep(0.05)

    # The backend's side: what private_access.switch_request writes and switch_state reads.
    def ask(self, verb="join"):
        folder = self.data / "tailnet-request"
        tmp = folder / f".request.{uuid.uuid4().hex}"
        tmp.write_text(verb + "\n")
        os.replace(tmp, folder / "request")

    def state(self) -> dict | None:
        p = self.data / "tailnet-state" / "state.json"
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return None

    def poll_until(self, pred, limit: float) -> dict | None:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            s = self.state()
            if s and pred(s):
                return s
            time.sleep(0.1)
        return self.state()

    def sign_in(self):
        (self.ts / "signed-in").touch()

    def deadline_taken(self, limit: float = 10) -> float:
        """The wall time the script read just before it took its deadline."""
        p = self.ts / "deadline-taken"
        end = time.monotonic() + limit
        while time.monotonic() < end:
            try:
                return float(p.read_text().strip())
            except (OSError, ValueError):
                time.sleep(0.02)
        raise AssertionError("the script never took its deadline")

    def deadline(self) -> float:
        """The wall time the window ends: whole seconds, so floor(taken) + N (see the clock note above)."""
        return int(self.deadline_taken()) + self.window_s

    def sign_in_before_deadline(self, lead: float):
        """The person signs in `lead` seconds before the window ends, wherever in a wall second it ends."""
        at = self.deadline() - lead
        while time.time() < at:
            time.sleep(min(0.02, max(at - time.time(), 0)))
        self.sign_in()

    def finish(self, limit=20) -> str:
        """Wait for the service to end; answers what it wrote to the journal."""
        run = self.runs[-1]
        try:
            _, err = run.communicate(timeout=limit)
        finally:
            self._stop.set()
        return err

    def stop(self):
        self._stop.set()
        for r in self.runs:
            if r.poll() is None:
                r.kill()


@pytest.fixture()
def host_of(tmp_path):
    made = []

    def make(deadline_at=None, fast_link=False, **env):
        h = Host(tmp_path, {k: str(v) for k, v in env.items()}, deadline_at=deadline_at, fast_link=fast_link)
        made.append(h)
        return h

    yield make
    for h in made:
        h.stop()


def _walk_to_link(h: Host) -> dict:
    """Ask, then poll as the panel does until the link is out; then the person reads it (show link)."""
    h.ask("join")
    s = h.poll_until(lambda s: s["state"] == "waiting", 10)
    assert s and s["state"] == "waiting", s
    assert s["login_url"] == LINK
    return s


def test_the_login_cli_ending_early_does_not_end_the_wait_and_a_later_sign_in_joins(host_of):
    """Try 2 of the walk, scaled: the CLI ends a little after the link is shown; the person signs in after that."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60, CLI_ENDS_S=1.5)
    _walk_to_link(h)
    time.sleep(1.0)            # the panel shows the link and polls
    time.sleep(1.5)            # the CLI has ended by now
    s = h.state()
    assert s["state"] == "waiting", s   # before the fix: join_failed, "the login link was not used in time"
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "joined", (s, err)
    assert s["url"] == "https://trinity-ss-test.owner.ts.net"
    assert "login exited 1" in err and "the IPN bus closed" in err   # the journal says what ended


def test_the_link_is_waited_on_for_the_whole_window_it_was_announced_for(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=6, CLI_ENDS_S=1)
    t0 = time.monotonic()
    s = _walk_to_link(h)
    assert s["expires_at"]
    time.sleep(4)
    assert h.state()["state"] == "waiting"            # long after the CLI ended, still waiting
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    h.finish()
    assert s["state"] == "join_failed" and s["reason"] == "the login link was not used in time"
    assert time.monotonic() - t0 >= 6 - 1             # a window of 6 on the whole-second clock
    assert (h.ts / "current").read_text().strip() == "ours"


def test_a_sign_in_while_the_cli_still_watches_joins(host_of):
    """Try 1 of the walk, scaled: shown, opened, signed in by a person, with the CLI still running."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60)
    _walk_to_link(h)
    time.sleep(1)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    h.finish()
    assert s["state"] == "joined", s


@pytest.mark.parametrize("after", ["Starting", "NeedsMachineAuth", "NeedsLogin", "Stopped"])
def test_whatever_tailscaled_says_after_the_cli_ends_the_host_follows_it_to_a_sign_in(host_of, after):
    """The cause of the early end is not known yet (the pool host's journal was not readable), so the wait must
    not depend on it: whatever state tailscaled shows once the CLI is gone, with or without a link, the host
    keeps following tailscaled until the window ends, and a sign-in within it joins."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60, CLI_ENDS_S=1, AFTER_CLI_STATE=after)
    _walk_to_link(h)
    time.sleep(2.5)            # the CLI has ended; tailscaled shows `after` with no link for a while
    s = h.state()
    assert s["state"] == "waiting", s
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "joined", (s, err)
    # The journal records each step, so the next walk names the cause from the host's own log.
    assert "login exited 1" in err
    assert f"tailscaled {after}" in err, err
    assert "tailscaled Running" in err, err


def test_when_tailscaled_stops_waiting_the_reason_is_the_true_one(host_of):
    """A link that really died is still followed to the end of its window (the host cannot tell a dead link
    from a slow one), and the reason then says tailscale stopped waiting, with what the CLI printed."""
    h = host_of(TAILNET_LOGIN_WAIT_S=4, CLI_ENDS_S=1, LINK_DIES=1)
    t0 = time.monotonic()
    _walk_to_link(h)
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    h.finish()
    assert time.monotonic() - t0 >= 4 - 1             # a window of 4 on the whole-second clock
    assert s["state"] == "join_failed"
    assert s["reason"] == "tailscale stopped waiting for the sign-in"
    assert "the IPN bus closed" in s["said"]
    assert (h.ts / "current").read_text().strip() == "ours"


def test_a_second_join_and_the_panels_reads_while_the_link_waits_do_not_end_it(host_of):
    """The panel's reads write nothing; a second ask while the link waits is taken and answered by this wait."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60)
    _walk_to_link(h)
    for _ in range(5):
        h.state()
        time.sleep(0.2)
    h.ask("join")
    time.sleep(1)
    assert h.state()["state"] == "waiting"
    assert len(h.runs) == 1
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    h.finish()
    assert s["state"] == "joined", s


def test_leave_while_the_link_waits_still_ends_it(host_of):
    h = host_of(TAILNET_LOGIN_WAIT_S=60, CLI_ENDS_S=1)
    _walk_to_link(h)
    time.sleep(1.5)
    h.ask("leave")
    s = h.poll_until(lambda s: s["state"] != "waiting", 10)
    h.finish()
    assert s["state"] == "left"
    assert (h.ts / "current").read_text().strip() == "ours"


# --- the last seconds of the window (validation -z0AX56ddQk1BewQvVcUzw, finding 1) ---

def test_a_sign_in_in_the_last_seconds_of_the_window_joins(host_of):
    """The person signs in just before the window ends; tailscaled has saved the new profile but is still
    Starting when the deadline passes. That sign-in is not dropped: the host gives it a short grace."""
    h = host_of(TAILNET_LOGIN_WAIT_S=4, CLI_ENDS_S=1, STARTING_S=2, TAILNET_SIGNIN_GRACE_S=10)
    _walk_to_link(h)
    h.sign_in_before_deadline(0.6)   # 0.6 s left; Running only ~1.4 s after the deadline
    s = h.poll_until(lambda s: s["state"] != "waiting", 20)
    err = h.finish()
    assert s["state"] == "joined", (s, err)   # before: join_failed, "the login link was not used in time"
    assert "tailscaled Starting" in err, err


def test_a_saved_profile_that_never_runs_in_the_grace_gets_its_own_reason(host_of):
    """Saved but still not Running when the grace ends: the host goes home, and the reason says the sign-in
    happened, not that the link went unused."""
    h = host_of(TAILNET_LOGIN_WAIT_S=4, CLI_ENDS_S=1, STARTING_S=60, TAILNET_SIGNIN_GRACE_S=2)
    t0 = time.monotonic()
    _walk_to_link(h)
    h.sign_in_before_deadline(0.6)
    s = h.poll_until(lambda s: s["state"] != "waiting", 20)
    h.finish()
    assert time.monotonic() - t0 >= 4 + 2 - 1         # window plus grace, one whole-second truncation
    assert s["state"] == "join_failed", s
    assert s["reason"] == "the sign-in went through but tailscale did not start on the new tailnet in time", s
    assert (h.ts / "current").read_text().strip() == "ours"


def test_no_grace_without_a_saved_profile(host_of):
    """An unused link ends at the deadline, as before: the grace is only for a sign-in tailscaled has saved."""
    h = host_of(TAILNET_LOGIN_WAIT_S=3, TAILNET_SIGNIN_GRACE_S=30)
    t0 = time.monotonic()
    _walk_to_link(h)
    s = h.poll_until(lambda s: s["state"] != "waiting", 20)
    h.finish()
    assert s["reason"] == "the login link was not used in time", s
    assert time.monotonic() - t0 < 3 + 10


def _has_epochrealtime() -> bool:
    if _BASH is None:
        return False
    out = subprocess.run([_BASH, "-c", 'echo "${EPOCHREALTIME:-}"'], capture_output=True, text=True).stdout
    return bool(out.strip())


@pytest.mark.skipif(not _has_epochrealtime(), reason="pinning the deadline in a wall second needs bash 5 ($EPOCHREALTIME)")
@pytest.mark.parametrize("edge", ["end", "start"])
@pytest.mark.parametrize("scenario", ["link dies", "last-second sign-in", "saved, never runs"])
def test_the_bounds_hold_wherever_in_a_wall_second_the_deadline_falls(host_of, edge, scenario):
    """#4989: the same three outcomes with the deadline taken at the end and at the start of a wall second, timed
    from the moment the script took it. At the end the window lasts barely more than N - 1 seconds, so a bound of N,
    or a sign-in timed as if the window lasted N seconds, fails there every time; at the start it lasts nearly N."""
    n, grace = 4, 2
    env = {"TAILNET_LOGIN_WAIT_S": n, "CLI_ENDS_S": 1}
    if scenario == "link dies":
        env["LINK_DIES"] = 1
    elif scenario == "last-second sign-in":
        env.update(STARTING_S=2, TAILNET_SIGNIN_GRACE_S=10)
    else:
        env.update(STARTING_S=60, TAILNET_SIGNIN_GRACE_S=grace)
    h = host_of(deadline_at=edge, fast_link=True, **env)
    _walk_to_link(h)
    taken = h.deadline_taken()
    frac = taken % 1
    assert (frac >= 0.9) if edge == "end" else (frac < 0.1), f"the deadline was not pinned to the {edge}: {taken}"
    if scenario != "link dies":
        h.sign_in_before_deadline(0.6)
    s = h.poll_until(lambda s: s["state"] != "waiting", 20)
    lasted = time.time() - taken
    err = h.finish()
    if scenario == "link dies":
        assert s["reason"] == "tailscale stopped waiting for the sign-in", (s, err)
        assert lasted >= n - 1, lasted
    elif scenario == "last-second sign-in":
        assert s["state"] == "joined", (s, err)
        assert "tailscaled Starting" in err, err
    else:
        assert s["reason"] == "the sign-in went through but tailscale did not start on the new tailnet in time", (s, err)
        assert lasted >= n + grace - 1, lasted


def test_the_whole_join_still_fits_under_the_units_timeout():
    """Pin: the unit kills the script at TimeoutStartSec, so link + window + grace + serve, at their defaults,
    must end before it. Read from the script and the unit start.sh writes: those two are the live consumers."""
    import re
    src = (_DEPLOY / "tailnet-switch.sh").read_text()

    def default(var):
        return int(re.search(r"\$\{" + var + r":-(\d+)\}", src).group(1))

    unit = (_DEPLOY / "start.sh").read_text()
    timeout_s = int(re.search(r"TimeoutStartSec=(\d+)min", unit).group(1)) * 60
    link_s = int(re.search(r"for _ in \$\(seq 1 (\d+)\)", src).group(1))
    grace = default("TAILNET_SIGNIN_GRACE_S")
    assert 0 < grace
    window = default("TAILNET_LOGIN_WAIT_S")
    # ent#1548: a `shown` at the window's end gives the link a second window, and HTTPS certificates switched on
    # afterwards get a third, with a second serve; the netmap wait on the way home is the last piece.
    worst = (link_s + 2 * window + grace + default("TAILNET_NETMAP_WAIT_S") + default("TAILNET_SERVE_WAIT_S")
             + window + default("TAILNET_SERVE_WAIT_S"))
    assert worst + 60 < timeout_s, (worst, timeout_s)


# --- the journal line (validation -z0AX56ddQk1BewQvVcUzw, finding 2) ---

def test_the_journal_says_a_link_pending_without_printing_the_link_again(host_of):
    """Each change in tailscaled's state is one readable journal line: "a link pending," then the CLI, never the
    link glued on after it (it is in state.json for the panel, and the journal need not repeat it)."""
    h = host_of(TAILNET_LOGIN_WAIT_S=60)
    _walk_to_link(h)
    time.sleep(0.6)
    h.sign_in()
    s = h.poll_until(lambda s: s["state"] != "waiting", 15)
    err = h.finish()
    assert s["state"] == "joined", (s, err)
    lines = [l for l in err.splitlines() if "join: tailscaled " in l]
    pending = [l for l in lines if "NeedsLogin" in l]
    assert pending and all(", a link pending, login CLI running," in l for l in pending), lines
    assert any(", no link pending, login CLI" in l for l in lines), lines
    assert all(LINK not in l and "login.tailscale.com" not in l for l in lines), lines
