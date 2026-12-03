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
#          back to the profile the host started on (`join_failed`).
#   leave  stop serving, log out of the owner's tailnet, switch back to the starting profile (`left`).
#
# The profile the host was on before its first join is kept in /var/lib/trinity-tailnet-switch,
# outside anything the backend can write.
set -euo pipefail

DATA="${1:?usage: tailnet-switch.sh <data-dir>}"
HOME_FILE=/var/lib/trinity-tailnet-switch/home-profile
LOGIN_WAIT="${TAILNET_LOGIN_WAIT:-30m}"
# Caddy's loopback site for `tailscale serve`, written by start.sh's Caddyfile render.
SERVE_TARGET="http://127.0.0.1:${TAILNET_SERVE_PORT:-18090}"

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
running()         { [ "$(tailscale status --json 2>/dev/null | jq -r '.BackendState // ""')" = "Running" ]; }
home_profile()    { cat "$HOME_FILE" 2>/dev/null || true; }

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
    elif [ "$cur" != "$home" ]; then
        state error --arg reason "already on another tailnet: leave first"
        return 1
    fi
    name="$(self_dns)"; name="${name%%.*}"
    [ -n "$name" ] || { state error --arg reason "this host has no tailnet name"; return 1; }

    out="$(mktemp)"
    # No DNS from the owner's tailnet: the host keeps resolving the internet as it always has.
    tailscale login --hostname="$name" --accept-dns=false --timeout="$LOGIN_WAIT" > "$out" 2>&1 &
    pid=$!
    for _ in $(seq 1 30); do
        url="$(grep -o 'https://login\.tailscale\.com/a/[A-Za-z0-9]*' "$out" | head -1 || true)"
        [ -n "$url" ] && break
        sleep 1
    done
    if [ -z "$url" ]; then
        kill "$pid" 2>/dev/null || true
        go_home || true
        state join_failed --arg reason "tailscale gave no login link"
        rm -f "$out"
        return 1
    fi
    state waiting --arg login_url "$url" \
        --arg expires_at "$(date -u -d "+${LOGIN_WAIT%m} minutes" +%FT%TZ)"
    if wait "$pid" && running && [ "$(current_profile)" != "$home" ]; then
        tailscale serve --bg --https=443 "$SERVE_TARGET" >/dev/null
        state joined --arg tailnet "$(tailscale status --json | jq -r '.CurrentTailnet.Name // ""')" \
            --arg url "https://$(self_dns)"
    else
        go_home || true
        state join_failed --arg reason "the login link was not used in time"
    fi
    rm -f "$out"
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
    [ ! -L "$data/tailnet-state" ] || rm -f "$data/tailnet-state"
    install -d -o root -g root -m 0755 "$data/tailnet-state"
    cd -P "$data/tailnet-state"
    [ "$(pwd -P)" = "$data/tailnet-state" ] || { echo "tailnet-state moved while entering it: refused" >&2; exit 1; }
    verb="$(take_request "$data")"
    [ -n "$verb" ] || exit 0
    if ! command -v tailscale >/dev/null 2>&1; then
        state error --arg reason "tailscale is not installed on this host"
        exit 0
    fi
    case "$verb" in
        join)   join ;;
        leave)  leave ;;
        linked) state error --arg reason "the request was a link: refused" ;;
        *)      state error --arg reason "unknown request" ;;
    esac
}
main
