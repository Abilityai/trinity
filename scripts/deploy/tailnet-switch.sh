#!/usr/bin/env bash
# tailnet-switch.sh — move this host onto its owner's own Tailscale tailnet, and back
# (abilityai/trinity-enterprise#1456). Runs as root, started by trinity-tailnet-switch.path
# (written by start.sh when TRINITY_TAILNET_SWITCH=1) whenever the backend asks.
#
#   tailnet-switch.sh <data-dir>
#
# The backend container cannot run tailscale on the host, so it asks: it writes one word into
# <data-dir>/tailnet-request/request (the backend's /data/tailnet-request/request). Nothing else
# is read from the request. The answer goes to <data-dir>/tailnet-state/state.json, which the
# backend can read and not write.
#
# The backend (uid 1000) owns <data-dir>, so it can rename either folder and put a link in its
# place, at any moment. The script therefore enters each folder once, checks that the folder it
# entered is the real one at the expected path, and then reads and writes only relative to it.
# A folder swapped later never redirects a read, a removal or a write. Every request is answered,
# a refusal included, and the request is removed first, so the path unit never loops on it.
#
#   join   log in to a new tailnet profile with no key. The state carries the login link for the
#          owner (`waiting`). Once the owner connects, publish the instance on the new tailnet with
#          `tailscale serve` (`joined`, with its https address). A link not used in time switches
#          back to the profile the host started on (`join_failed`). So does a tailnet that will not
#          serve the instance over HTTPS (abilityai/trinity-enterprise#1505): `serve` prints why and
#          a link to turn HTTPS certificates on, then exits or waits; what it printed is kept in the
#          state (`said`, with `fix` naming the setting) and the host goes back to its starting
#          profile, so the owner can ask for a new link once the setting is on. A `leave` asked
#          while the join waits ends it at once: the host goes back and answers `left`.
#          The wait follows tailscaled, not the `tailscale login` process (abilityai/trinity-enterprise#1510):
#          the CLI only watches a login tailscaled runs, and it can end early (on a pool host it ended within
#          seconds of the person using the link, one to two minutes in). While tailscaled still waits on the
#          link, and whatever else it shows once the CLI is gone, the host keeps following it up to
#          TAILNET_LOGIN_WAIT_S; once it runs on the new profile the join goes on to serve. A sign-in tailscaled
#          has saved as a new profile, but is not yet running, when the window ends gets TAILNET_SIGNIN_GRACE_S
#          more before the host decides; still not running then, the reason says the sign-in went through. When the window
#          ends with tailscaled no longer offering a link, the reason says so, with what the CLI printed
#          (`said`). Every step, and every change in tailscaled's state, goes to the journal (stderr).
#          A sign-in with an account on the tailnet the host already starts on lands on the starting profile:
#          tailscaled reuses a saved profile with the same node ID (ipn/ipnlocal/profiles.go, SetPrefs), writes
#          the login's prefs over it, and the node is now the person's, its tags gone. That is named as what it
#          is (join_failed, "you signed in to the network this instance was already on; ..."), never "went
#          back"; the host stays on that profile (no logout: that would take it off the tailnet), its prefs are
#          put back with `tailscale set` (Tailscale SSH excepted while the node is a person's and untagged: it stays off and
#          the state says so, `ssh_left_off`), and the tags Tailscale took are named (`tags_lost`): the host cannot
#          give them back itself, only the tailnet's admin console or a tagged auth key can.
#          A tailnet that will not serve because HTTPS certificates are off (abilityai/trinity-enterprise#1548):
#          Tailscale's own `serve` prints a link to the setting and then waits for the node to be given the
#          `https` capability, or exits (cmd/tailscale/cli/serve_v2.go, enableFeatureInteractive). The node is
#          on the owner's tailnet throughout; nothing about the refusal takes it off. So the host stays there,
#          answers `needs_https` (with `fix_url`, Tailscale's link to the setting), waits up to
#          TAILNET_LOGIN_WAIT_S for the capability (`tailscale status --json`: Self.CapMap.https, or
#          CertDomains), then serves again: no second sign-in. Not switched on in that time, it goes back
#          (`join_failed`, `fix`), as before.
#          The link's window starts again when the owner is shown it (ent#1548): a `shown` request taken
#          while the link waits gives it TAILNET_LOGIN_WAIT_S from then, once; the `waiting` answer is
#          written again with the new `expires_at` and the same `issued_at`, so the instance still knows
#          that link as the one it handed out.
#          A `shown` with no wait running (after a restart, or while the host settles) changes nothing. A `join`
#          whose last answer was a wait (`waiting`, `needs_https`) the host's restart cut short goes home first.
#   leave  stop serving, log out of the owner's tailnet, switch back to the starting profile (`left`).
#   check  write the `joined` answer again with what Tailscale says now (its key expiry, ent#1537);
#          nothing changes on the host, and nothing is written off the owner's tailnet.
#
# The profile the host was on before its first join is kept in /var/lib/trinity-tailnet-switch,
# outside anything the backend can write.
set -euo pipefail

DATA="${1:?usage: tailnet-switch.sh <data-dir>}"
HOME_FILE=/var/lib/trinity-tailnet-switch/home-profile
# How long a login link is waited on, in seconds: what the panel tells the person (expires_at).
LOGIN_WAIT_S="${TAILNET_LOGIN_WAIT_S:-1800}"
# A sign-in tailscaled has saved, but not yet runs, when the window ends is waited on this much longer, in
# seconds, before the host decides. Link (30s) + two windows (a `shown` at the end of the first, ent#1548) + this
# + netmap + SERVE_WAIT_S + a window for HTTPS certificates + SERVE_WAIT_S stays under the unit's 110 minutes.
SIGNIN_GRACE_S="${TAILNET_SIGNIN_GRACE_S:-60}"
# Back on the starting profile, who the node is can only be read once tailscaled has its netmap (or the login said
# "Success."): waited on this much, in seconds, before deciding whether someone signed in (ent#1510).
NETMAP_WAIT_S="${TAILNET_NETMAP_WAIT_S:-30}"
# How often the wait reads tailscaled and the request folder.
POLL_S="${TAILNET_POLL_S:-2}"
# Caddy's loopback site for `tailscale serve`, written by start.sh's Caddyfile render.
SERVE_TARGET="http://127.0.0.1:${TAILNET_SERVE_PORT:-18090}"
# How long `tailscale serve` may wait for the owner to allow HTTPS certificates on their tailnet.
SERVE_WAIT_S="${TAILNET_SERVE_WAIT_S:-120}"
SAID_MAX=600
DATA_REAL=""   # the real data folder, set by main
LOGIN_URL=""   # the waiting login link, and when it was issued (ent#1548: the `shown` restatement keeps both)
ISSUED_AT=""

state() {   # state <name> [--arg key value]...  Written whole into the current folder (main enters
            # tailnet-state once), then moved into place.
    local tmp
    tmp="$(mktemp ./.state.XXXXXX)"
    jq -n --arg state "$1" --arg at "$(date -u +%FT%TZ)" "${@:2}" \
        '{state: $state, at: $at} + ($ARGS.named | del(.state, .at))' > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" ./state.json
}

current_profile() { tailscale switch --list | awk '$NF ~ /\*$/ {print $1}'; }
self_dns()        { tailscale status --json | jq -r '.Self.DNSName // "" | rtrimstr(".")'; }
backend_state()   { tailscale status --json 2>/dev/null | jq -r '.BackendState // ""' 2>/dev/null || true; }
auth_url()        { tailscale status --json 2>/dev/null | jq -r '.AuthURL // ""' 2>/dev/null || true; }
running()         { [ "$(backend_state)" = "Running" ]; }
log()             { echo "tailnet-switch: $*" >&2; }   # the journal: what the host saw, for the next walk
home_profile()    { cat "$HOME_FILE" 2>/dev/null || true; }
# Who the node is: "<user id>|<tags>". Before tailscaled has a netmap (just switched, or restarted) Self carries no
# user (0) and no tags: the user id is then empty, read as unknown, never as someone else (ent#1510).
identity()        { tailscale status --json 2>/dev/null | jq -r '"\(if (.Self.UserID // 0) == 0 then "" else .Self.UserID end)|\((.Self.Tags // []) | join(","))"' 2>/dev/null || true; }
in_netmap()       { [ "$(tailscale status --json 2>/dev/null | jq -r '.Self.InNetworkMap // false' 2>/dev/null)" = true ]; }
serving()         { tailscale serve status --json 2>/dev/null | jq -e '.TCP["443"] // empty' >/dev/null 2>&1; }
# The node may get HTTPS certificates on this tailnet: the `https` node capability Tailscale's serve waits for
# (tailcfg/nodecap: HTTPS = "https"), or the cert domains control sends once the setting is on (ent#1548).
https_on()        { tailscale status --json 2>/dev/null | jq -e '((.Self.CapMap // {}) | has("https")) or ((.CertDomains // []) | length > 0)' >/dev/null 2>&1; }
# Tailscale's printed refusal when HTTPS certificates are off, on its own wording only (never the bare word https).
https_refusal()   { grep -qiE 'serve is not enabled on your tailnet|login\.tailscale\.com/f/serve|does not support getting TLS certs' "$1" 2>/dev/null; }
# The host's last answer (in the current folder, tailnet-state) was a wait: a new run only starts once none runs, so
# a `waiting` or `needs_https` left behind is a wait a host restart cut short (ent#1548).
last_was_a_wait() { [ -f ./state.json ] && [ ! -L ./state.json ] \
                        && jq -e '.state == "waiting" or .state == "needs_https"' ./state.json >/dev/null 2>&1; }
iso_in()          { date -u -d "@$(( $(date +%s) + $1 ))" +%FT%TZ; }

# What a tailscale command printed, as the owner may read it: control characters but newlines out,
# at most SAID_MAX bytes.
said_of() { tr -d '\000-\011\013-\037\177' < "$1" | head -c "$SAID_MAX"; }

go_home() {
    local home
    home="$(home_profile)"
    [ -n "$home" ] || return 1
    tailscale serve --https=443 off >/dev/null 2>&1 || true
    if [ "$(current_profile)" != "$home" ]; then
        tailscale logout >/dev/null 2>&1 || true
    fi
    tailscale switch "$home" >/dev/null
}

join() {
    local cur home name out pid url=""
    cur="$(current_profile)"
    home="$(home_profile)"
    if [ -z "$home" ]; then
        [ -n "$cur" ] || { state error --arg reason "this host is not on any tailnet"; return 1; }
        install -d -m 0700 "$(dirname "$HOME_FILE")"
        echo "$cur" > "$HOME_FILE"
        home="$cur"
    elif [ "$cur" != "$home" ] && last_was_a_wait; then
        # ent#1548: the host restarted inside a join (the link's wait or the HTTPS wait) and is still on the person's
        # profile, not serving. Nothing waits any more, so asking for a new link goes home and starts over.
        log "join: the last answer was a wait cut short ($(jq -r '.state // ""' ./state.json 2>/dev/null)); going home first"
        go_home || { state error --arg reason "could not switch back to the starting tailnet"; return 1; }
        cur="$(current_profile)"
    elif [ "$cur" != "$home" ]; then
        state error --arg reason "already on another tailnet: leave first"
        return 1
    fi
    name="$(self_dns)"; name="${name%%.*}"
    [ -n "$name" ] || { state error --arg reason "this host has no tailnet name"; return 1; }

    # Who the host is on its starting profile, and its prefs, before the login can write over them (ent#1510).
    local who prefs
    who="$(identity)"
    prefs="$(mktemp)"
    # Only the fields put back are kept: the full prefs carry the node's keys (Persist).
    { tailscale debug prefs 2>/dev/null || true; } \
        | jq '{RunSSH, CorpDNS, RouteAll, ShieldsUp, Hostname, AdvertiseRoutes}' > "$prefs" 2>/dev/null || : > "$prefs"

    out="$(mktemp)"
    # No DNS from the owner's tailnet: the host keeps resolving the internet as it always has.
    # Twice the window: a `shown` taken at its very end gives the link one more window (ent#1548).
    tailscale login --hostname="$name" --accept-dns=false --timeout="$((2 * LOGIN_WAIT_S))s" > "$out" 2>&1 &
    pid=$!
    log "join: login started (pid $pid), home profile $home"
    for _ in $(seq 1 30); do
        url="$(grep -o 'https://login\.tailscale\.com/a/[A-Za-z0-9]*' "$out" | head -1 || true)"
        [ -n "$url" ] && break
        sleep 1
    done
    if [ -z "$url" ]; then
        log "join: no login link; login said: $(said_of "$out" | tr '\n' ' ')"
        kill "$pid" 2>/dev/null || true
        go_home || true
        state join_failed --arg reason "tailscale gave no login link" --arg said "$(said_of "$out")"
        rm -f "$out" "$prefs"
        return 1
    fi
    local deadline=$((SECONDS + LOGIN_WAIT_S))
    LOGIN_URL="$url"; ISSUED_AT="$(date -u +%FT%TZ)"
    state waiting --arg login_url "$url" --arg issued_at "$ISSUED_AT" --arg expires_at "$(iso_in "$LOGIN_WAIT_S")"
    log "join: waiting on the login link for ${LOGIN_WAIT_S}s"
    local rc=0
    await_login "$pid" "$home" "$deadline" "$out" || rc=$?
    case "$rc" in
        0) log "join: signed in on profile $(current_profile)"
           kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true   # tailscaled runs on without it
           rm -f "$prefs"; serve_here "$out"; return 0 ;;
        2) log "join: leave asked while the link waited"; go_home || true; state left ;;
        3) log "join: the link was not used in ${LOGIN_WAIT_S}s"; go_home || true
           state join_failed --arg reason "the login link was not used in time" ;;
        4) local now
           settle_home "$pid" "$out"
           now="$(identity)"
           # Someone signed in when the login said so, or when the node is now someone else: both user ids known.
           if grep -q 'Success\.' "$out" || { [ -n "${now%%|*}" ] && [ -n "${who%%|*}" ] && [ "$now" != "$who" ]; }; then
               same_tailnet "$who" "$prefs" "$out"
           else
               log "join: the host went back to its starting profile while the link waited"; go_home || true
               state join_failed --arg reason "the host went back to its starting tailnet while the link waited" \
                   --arg said "$(said_of "$out")"
           fi ;;
        5) log "join: signed in, but tailscaled was not running on the new profile ${SIGNIN_GRACE_S}s after the window ended"
           go_home || true
           state join_failed --arg reason "the sign-in went through but tailscale did not start on the new tailnet in time" \
               --arg said "$(said_of "$out")" ;;
        *) log "join: the window ended and tailscale had stopped waiting for the sign-in (state $(backend_state))"; go_home || true
           state join_failed --arg reason "tailscale stopped waiting for the sign-in" --arg said "$(said_of "$out")" ;;
    esac
    rm -f "$out" "$prefs"
    return 0
}

# The person signed in with an account on the tailnet the host starts on (ent#1510). tailscaled kept the starting
# profile (same node), now under the person, with the login's prefs. Leave it on that profile, put its prefs back,
# and say what could not be put back: the node's tags (and with them, its key no longer exempt from expiry).
same_tailnet() {
    local who="$1" prefs="$2" out="$3" before_tags now_tags lost="" ssh_off="" extra=()
    before_tags="${who#*|}"
    now_tags="$(identity)"; now_tags="${now_tags#*|}"
    log "join: the sign-in landed on the starting profile $(current_profile): an account on the tailnet this host is already on"
    tailscale serve --https=443 off >/dev/null 2>&1 || true
    # Tailscale SSH is not turned back on while the node is a person's and no tag covers it (an unknown tag set
    # counts as none): the tailnet's default policy lets a node's owner SSH into it (ruling on trinity#5016).
    if [ -z "$now_tags" ] && [ "$(jq -r '.RunSSH // false' "$prefs" 2>/dev/null)" = true ]; then
        ssh_off="Tailscale SSH was left off: this machine now belongs to the account that signed in and has no tags, so that account could SSH into it; the pool's owner turns it on (tailscale set --ssh) after re-tagging it"
        log "join: $ssh_off"
    fi
    restore_prefs "$prefs" "$([ -n "$ssh_off" ] && echo off || echo as-was)"
    [ -z "$ssh_off" ] || extra+=(--arg ssh_left_off "$ssh_off")
    if [ -n "$before_tags" ] && [ "$now_tags" != "$before_tags" ]; then
        lost="$before_tags"
        log "join: tags $lost were NOT restored: the node is now owned by the account that signed in. Tailscale gives a machine its tags back only from the tailnet's admin console (Machines, Edit ACL tags) or a new login with a tagged auth key; this host holds neither"
    fi
    if [ -n "$lost" ]; then
        state join_failed --arg reason "you signed in to the network this instance was already on; sign in with your own Tailscale account" \
            --arg said "$(said_of "$out")" --arg tags_lost "$lost" "${extra[@]}"
    else
        state join_failed --arg reason "you signed in to the network this instance was already on; sign in with your own Tailscale account" \
            --arg said "$(said_of "$out")" "${extra[@]}"
    fi
}

# The host is back on its starting profile (await_login answered 4, the login CLI still running): waits up to
# NETMAP_WAIT_S for the login to print "Success." or for tailscaled to have its netmap, since until then Self
# names no user and no tags, and a host merely put back (a tailscaled restart) would read as someone else's.
# Then stops the login CLI.
settle_home() {
    local pid="$1" out="$2" end=$((SECONDS + NETMAP_WAIT_S))
    while [ "$SECONDS" -lt "$end" ]; do
        grep -q 'Success\.' "$out" && break
        in_netmap && break
        sleep "$POLL_S"
    done
    kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
    log "join: back on the starting profile; login said Success: $(grep -q 'Success\.' "$out" && echo yes || echo no), netmap: $(in_netmap && echo yes || echo no), node $(identity)"
}

# Puts back the prefs `tailscale debug prefs` printed before the login (<file>), as far as `tailscale set` reaches.
# <ssh>: `as-was` puts Tailscale SSH back as it was; `off` leaves it off (see same_tailnet).
restore_prefs() {
    local file="$1" ssh="${2:-as-was}" args
    if ! jq -e 'type == "object"' "$file" >/dev/null 2>&1; then
        log "join: the starting prefs were not readable before the login; nothing put back"
        return 0
    fi
    mapfile -t args < <(jq -r --arg ssh "$ssh" '
        "--ssh=\(if $ssh == "off" then false else (.RunSSH // false) end)", "--accept-dns=\(.CorpDNS // false)", "--accept-routes=\(.RouteAll // false)",
        "--shields-up=\(.ShieldsUp // false)", "--hostname=\(.Hostname // "")",
        "--advertise-routes=\((.AdvertiseRoutes // []) | map(select(. != "0.0.0.0/0" and . != "::/0")) | join(","))",
        "--advertise-exit-node=\((.AdvertiseRoutes // []) | any(. == "0.0.0.0/0" or . == "::/0"))"' "$file")
    if tailscale set "${args[@]}" >/dev/null 2>&1; then
        log "join: the starting prefs put back: ${args[*]}"
    else
        log "join: could not put the starting prefs back (${args[*]})"
    fi
}

# Waits for the owner to use the login link: on tailscaled's own state, never on the login CLI's lifetime
# (abilityai/trinity-enterprise#1510). Answers 0 once tailscaled runs on a profile other than <home>, 2 when
# `leave` was asked, 4 when the host is back on <home>; at <deadline> (in $SECONDS) 3, or 1 when the CLI had
# ended and tailscaled no longer waited on a link by then. Why the CLI ended early on a pool host is not known
# yet, so nothing here depends on it: whatever tailscaled shows once the CLI is gone, the host follows it until
# the window ends, and every change it sees goes to the journal. A new profile tailscaled has saved but does not
# yet run (and no longer needs a login) at <deadline> gets SIGNIN_GRACE_S more; still not running then: 5. The login CLI is stopped on every
# answer but 0 and 4 (on 4, settle_home stops it once it has had its chance to say "Success.").
await_login() {
    local pid="$1" home="$2" deadline="$3" out="$4" verb st cli=running prof url seen="" now grace_end="" shown=""
    while :; do
        verb="$(take_request "$DATA_REAL")"
        [ -z "$verb" ] || log "join: request '$verb' taken while the link waits"
        if [ "$verb" = shown ] && [ -z "$shown" ] && [ -z "$grace_end" ]; then
            # ent#1548: the owner sees the link now; its window starts now, once.
            shown=1
            deadline=$((SECONDS + LOGIN_WAIT_S))
            state waiting --arg login_url "$LOGIN_URL" --arg issued_at "$ISSUED_AT" --arg expires_at "$(iso_in "$LOGIN_WAIT_S")"
            log "join: the link was shown; it waits ${LOGIN_WAIT_S}s from now"
        fi
        if [ "$verb" = leave ]; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            return 2
        fi
        if [ "$cli" = running ] && ! kill -0 "$pid" 2>/dev/null; then
            local crc=0
            wait "$pid" 2>/dev/null || crc=$?
            cli=ended
            log "join: login exited $crc after $((LOGIN_WAIT_S - (deadline - SECONDS)))s; it said: $(said_of "$out" | tr '\n' ' ')"
        fi
        st="$(backend_state)"
        prof="$(current_profile)"
        url="$(auth_url)"
        now="$st|${prof:-<new>}|${url:+link}"
        if [ "$now" != "$seen" ]; then
            log "join: tailscaled ${st:-<no answer>}, profile ${prof:-<new, unsaved>}, $([ -n "$url" ] && echo "a link pending" || echo "no link pending"), login CLI $cli, $((deadline - SECONDS))s left"
            seen="$now"
        fi
        if [ "$st" = Running ] && [ -n "$prof" ] && [ "$prof" != "$home" ]; then
            return 0
        fi
        if [ -n "$prof" ] && [ "$prof" = "$home" ]; then
            return 4   # the CLI keeps running: its "Success." is what settle_home waits on
        fi
        if [ "$SECONDS" -ge "$deadline" ] && [ -z "$grace_end" ] && [ -n "$prof" ] && [ "$st" != NeedsLogin ]; then
            # Signed in at the last moment: the new profile is saved and past NeedsLogin, tailscaled is still
            # bringing it up. A profile still on NeedsLogin was never signed in to: no grace.
            grace_end=$((SECONDS + SIGNIN_GRACE_S))
            log "join: the window ended with the sign-in saved on profile $prof, tailscaled ${st:-<no answer>}; waiting up to ${SIGNIN_GRACE_S}s for it to run"
        fi
        if [ -n "$grace_end" ] && [ "$SECONDS" -ge "$grace_end" ]; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            return 5
        fi
        if [ "$SECONDS" -ge "$deadline" ] && [ -z "$grace_end" ]; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            # The true reason: a link tailscaled still offered went unused; one it had dropped could not be used.
            if [ "$cli" = ended ] && { [ "$st" != NeedsLogin ] || [ -z "$url" ]; }; then return 1; fi
            return 3
        fi
        sleep "$POLL_S"
    done
}

# On the owner's tailnet now: publish the instance there. Whatever serve prints is kept, never thrown
# away: on a tailnet that does not allow HTTPS certificates it is the owner's only way to learn why.
serve_here() {
    local out="$1" rc=0 said
    serve_once "$out" || rc=$?
    if [ "$rc" = 6 ]; then
        # ent#1548: HTTPS certificates are off. The node is still on the owner's tailnet: stay, say what to
        # switch on (with Tailscale's own link), wait for it, and serve again. No second sign-in.
        said="$(said_of "$out")"
        local fix_url end=$((SECONDS + LOGIN_WAIT_S))
        fix_url="$(printf '%s' "$said" | grep -o 'https://login\.tailscale\.com/f/[A-Za-z0-9?=&_.-]*' | head -1 || true)"
        state needs_https --arg reason "this tailnet does not allow HTTPS certificates" --arg fix "https_certificates" \
            --arg fix_url "$fix_url" --arg said "$said" --arg url "https://$(self_dns)" --arg expires_at "$(iso_in "$LOGIN_WAIT_S")"
        log "join: HTTPS certificates are off on this tailnet; staying on it and waiting ${LOGIN_WAIT_S}s for them"
        rc=0
        await_https "$end" || rc=$?
        case "$rc" in
            0) log "join: HTTPS certificates are on now; serving again"
               rc=0; serve_once "$out" || rc=$? ;;
            2) log "join: leave asked while waiting for HTTPS certificates"; go_home || true; state left
               rm -f "$out"; return 0 ;;
            *) log "join: HTTPS certificates were not switched on in ${LOGIN_WAIT_S}s"; go_home || true
               state join_failed --arg reason "this tailnet does not allow HTTPS certificates" \
                   --arg said "$said" --arg fix "https_certificates" --arg fix_url "$fix_url"
               rm -f "$out"; return 0 ;;
        esac
    fi
    if [ "$rc" = 2 ]; then
        go_home || true
        state left
        rm -f "$out"
        return 0
    fi
    if [ "$rc" = 0 ] && serving; then
        joined_state
        rm -f "$out"
        return 0
    fi
    said="$(said_of "$out")"
    rm -f "$out"
    go_home || true
    # Matched on Tailscale's own wording only, never on the bare word https (any error carrying a URL has
    # it): the control server's "Serve is not enabled on your tailnet" with its login.tailscale.com/f/serve
    # link, and the cert path's "your Tailscale account does not support getting TLS certs".
    if printf '%s' "$said" | grep -qiE 'serve is not enabled on your tailnet|login\.tailscale\.com/f/serve|does not support getting TLS certs'; then
        state join_failed --arg reason "this tailnet does not allow HTTPS certificates" \
            --arg said "$said" --arg fix "https_certificates"
    else
        state join_failed --arg reason "tailscale could not serve this instance on the tailnet" --arg said "$said"
    fi
}

# One `tailscale serve` into <out>, taking any request meanwhile. Answers 0 when it ended well, 1 when it failed
# or SERVE_WAIT_S passed, 2 when `leave` was asked, 6 when it printed Tailscale's HTTPS-certificates refusal and
# the node does not have them (it is stopped then: it would only wait or exit, ent#1548). On a refusal the
# `https` capability is read before deciding: a serve that printed the refusal and is now serving is not one.
serve_once() {
    local out="$1" pid start=$SECONDS verb
    : > "$out"
    tailscale serve --bg --https=443 "$SERVE_TARGET" > "$out" 2>&1 &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        verb="$(take_request "$DATA_REAL")"
        if [ "$verb" = leave ]; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            return 2
        fi
        if https_refusal "$out" && ! https_on; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            return 6
        fi
        if [ $((SECONDS - start)) -ge "$SERVE_WAIT_S" ]; then
            kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
            return 1
        fi
        sleep "$POLL_S"
    done
    if wait "$pid"; then
        { https_refusal "$out" && ! serving; } && return 6
        return 0
    fi
    https_refusal "$out" && ! https_on && return 6
    return 1
}

# Waits until the node may get HTTPS certificates (answers 0), `leave` is asked (2) or <end> (in $SECONDS) passes
# (3), on the owner's tailnet (ent#1548).
await_https() {
    local end="$1" verb
    while :; do
        verb="$(take_request "$DATA_REAL")"
        [ -z "$verb" ] || log "join: request '$verb' taken while waiting for HTTPS certificates"
        [ "$verb" = leave ] && return 2
        https_on && return 0
        [ "$SECONDS" -ge "$end" ] && return 3
        sleep "$POLL_S"
    done
}

# The `joined` answer, with the node key's expiry (abilityai/trinity-enterprise#1537): the host signed
# in interactively, so its key expires on the owner's tailnet's schedule unless they turn expiry off
# for this machine in their admin console. `key_expiry` is Tailscale's Self.KeyExpiry, "" when the key
# does not expire (Tailscale leaves the field out then).
joined_state() {
    local st
    st="$(tailscale status --json)"
    state joined --arg tailnet "$(printf '%s' "$st" | jq -r '.CurrentTailnet.Name // ""')" \
        --arg url "https://$(printf '%s' "$st" | jq -r '.Self.DNSName // "" | rtrimstr(".")')" \
        --arg key_expiry "$(printf '%s' "$st" | jq -r '.Self.KeyExpiry // ""')"
}

# `check`: the `joined` answer again, with what Tailscale says now. Changes nothing on the host, and
# writes nothing unless the host is still on the owner's tailnet, running and serving: any other
# answer (left, a failure, an expired key that needs a login) stays as it was.
check() {
    local home cur
    home="$(home_profile)"
    cur="$(current_profile)"
    if [ -n "$home" ] && [ -n "$cur" ] && [ "$cur" != "$home" ] && running && serving; then
        joined_state
    fi
}

leave() {
    if [ -z "$(home_profile)" ]; then
        state left
        return 0
    fi
    go_home || { state error --arg reason "could not switch back to the starting tailnet"; return 1; }
    state left
}

take_request() {   # Prints the request's verb (at most 8 bytes) and removes the request.
    local dir="$1/tailnet-request" verb=""
    cd -P "$dir" 2>/dev/null || return 0
    if [ "$(pwd -P)" != "$dir" ]; then   # a link: never read through it; remove the link itself
        rm -f "$dir"
        echo "linked"
        return 0
    fi
    [ -e request ] || [ -L request ] || return 0
    if [ -f request ] && [ ! -L request ]; then
        read -r -n 8 verb < request || true
    else
        verb="linked"
    fi
    rm -f request
    echo "$verb"
}

main() {
    local data verb
    data="$(cd -P "$DATA" && pwd -P)"
    DATA_REAL="$data"
    [ ! -L "$data/tailnet-state" ] || rm -f "$data/tailnet-state"
    install -d -o root -g root -m 0755 "$data/tailnet-state"
    cd -P "$data/tailnet-state"
    [ "$(pwd -P)" = "$data/tailnet-state" ] || { echo "tailnet-state moved while entering it: refused" >&2; exit 1; }
    verb="$(take_request "$data")"
    [ -n "$verb" ] || exit 0
    if [ "$verb" != shown ] && ! command -v tailscale >/dev/null 2>&1; then
        state error --arg reason "tailscale is not installed on this host"
        exit 0
    fi
    case "$verb" in
        join)   join ;;
        leave)  leave ;;
        check)  check ;;
        # ent#1548: the instance writes `shown` whenever the link is read; only a running wait takes it. Arriving
        # here (no wait running: after a restart, or during the settle wait) it changes nothing and writes nothing.
        shown)  ;;
        linked) state error --arg reason "the request was a link: refused" ;;
        *)      state error --arg reason "unknown request" ;;
    esac
}
main
