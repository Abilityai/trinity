#!/bin/bash

set -e

cd "$(dirname "$0")/../.."

# --- Shared .env + compose-project helpers (#2280) ---------------------------
# Five call sites were each hand-rolling `grep ... | cut -d'=' -f2- | tr -d
# '[:space:]'`, which is NOT how compose reads the same file. Compose strips
# surrounding quotes and a trailing ` # comment`, and it PRESERVES internal
# spaces; the hand-rolled form did the opposite on all three counts. That
# matters more than it looks, because these values are `export`ed — and compose
# gives the shell environment precedence over `.env`, so a mis-parse here
# silently OVERRODE a perfectly valid operator line and then blamed them for it
# (`TRINITY_IMAGE_TAG="v0.9.0"` became `"v0.9.0"`, the pull failed, and the
# error message pointed at "image-tag spelling").
#
# Behaviour verified against `docker compose config` (compose-go dotenv):
#     X="v0.9.0"        -> v0.9.0        (quotes stripped)
#     X=v0.9.0  # pin   -> v0.9.0        (inline comment stripped)
#     X=/srv/my dir     -> /srv/my dir   (internal spaces preserved)
#     X='has#hash'      -> has#hash      ('#' inside quotes is literal)
env_value() {
    local key="$1" line val
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" .env 2>/dev/null | tail -1) || true
    [ -n "$line" ] || return 0
    val=${line#*=}
    case "$val" in
        \"*\"*) val=${val#\"}; val=${val%%\"*} ;;
        \'*\'*) val=${val#\'}; val=${val%%\'*} ;;
        *)
            # Unquoted: whitespace followed by '#' starts a comment.
            case "$val" in *" #"*) val=${val%%" #"*} ;; esac
            case "$val" in *"	#"*) val=${val%%"	#"*} ;; esac
            val="${val#"${val%%[![:space:]]*}"}"
            val="${val%"${val##*[![:space:]]}"}"
            ;;
    esac
    printf '%s' "$val"
}

# Compose's own project-name rule, not an approximation of it: lowercase, keep
# only [a-z0-9_-], drop every other character, then trim leading '_' and '-'.
# Verified empirically: directory `proj_Trin-ity!x` -> project `proj_trin-ityx`;
# `--_Foo.Bar` -> `foobar`; `COMPOSE_PROJECT_NAME` wins, shell over `.env`.
#
# This replaces TWO disagreeing derivations. `tr -cd '[:alnum:]'` also stripped
# '_' and '-', which compose KEEPS — so in a checkout named `project_trinity`
# (the layout CLAUDE.md documents), `trinity-dev`, or a worktree like
# `trinity-2280`, the derived name matched no real volume, `docker volume
# inspect` missed, and the dev<->hosted data guard below failed OPEN on exactly
# the directory names most likely to be in use. `volume_exists()` had a third
# spelling (`basename "$PWD"`, no lowercase, no filtering), which missed
# whenever the directory contained an uppercase letter or a '.'.
compose_project_name() {
    local raw="${COMPOSE_PROJECT_NAME:-}"
    [ -n "$raw" ] || raw=$(env_value COMPOSE_PROJECT_NAME)
    [ -n "$raw" ] || raw=$(basename "$PWD")
    printf '%s' "$raw" \
        | tr '[:upper:]' '[:lower:]' \
        | tr -cd 'a-z0-9_-' \
        | sed 's/^[_-]*//'
}

# `set_env_key` lives in env-file.sh so every `.env` writer shares one copy,
# because a `.env` writer that disagrees with itself corrupts credentials
# silently.
. ./scripts/deploy/env-file.sh
# -----------------------------------------------------------------------------

# The public-IP refresh timer runs this every five minutes; a banner each time
# is journal noise with nothing behind it.
_quiet_banner=0
for _arg in "$@"; do [ "$_arg" = "--refresh-ip" ] && _quiet_banner=1; done
if [ "$_quiet_banner" = "0" ]; then
echo "====================================="
echo "Trinity Agent Platform - Starting"
echo "====================================="
echo ""
fi

# --- Mode + pre-flight (#39: agent-driven one-shot install) -------------------
# Unattended/agent mode removes interactive hard-stops — required inputs are
# auto-generated-and-surfaced instead of prompting. An agent installing Trinity
# passes TRINITY_UNATTENDED=1 or --unattended so the happy path never blocks on
# a TTY. Whatever gets generated is echoed back in the final summary.
UNATTENDED="${TRINITY_UNATTENDED:-0}"
for _arg in "$@"; do [ "$_arg" = "--unattended" ] && UNATTENDED=1; done

# --- Hosted (pull-only) mode (#2280) -----------------------------------------
# `--hosted` runs the SAME install against prebuilt GHCR images instead of
# building from source: docker-compose.hosted.yml plus a pulled-and-retagged
# agent base image. It is a flag on this script rather than a second script on
# purpose — everything else an install needs (secret generation, the
# ADMIN_PASSWORD contract #2381 made honest, DOCKER_GID detection, the serving
# health poll, the next-steps card) is identical, and a parallel copy of it is
# precisely the shape that has gone stale here before (#1039, #1056, #1707,
# #1871). One code path, one behaviour, two image sources.
HOSTED="${TRINITY_HOSTED:-0}"
for _arg in "$@"; do [ "$_arg" = "--hosted" ] && HOSTED=1; done

# Compose file selection. Dev/default passes NO -f so `docker compose` merges
# docker-compose.yml + docker-compose.override.yml as it always has; hosted
# passes an explicit -f, which (deliberately, same as prod) disables that
# auto-merge.
COMPOSE_FILES=()
if [ "$HOSTED" = "1" ]; then
    COMPOSE_FILES=(-f docker-compose.hosted.yml)
fi
# The image tag every hosted pull resolves is settled AFTER .env exists — see
# resolve_image_tag() below. Resolving it here would be too early to read the
# file, which is the only place an --unattended or marketplace install can
# persist it.

# --- Provision a bare cloud VM (--provision, #2380) ---------------------------
# Bring a BARE Ubuntu VM to the state the install below already assumes: Docker,
# a pinned Caddy terminating TLS on the machine's own public IP, a host
# firewall, and the handful of `.env` keys only the machine itself knows.
#
# It is a switch on this script for the same reason --hosted is one. This logic
# existed in THREE places — the Packer bakery (build time), the Packer first
# boot (per droplet), and a hand-written script pasted into the DigitalOcean
# deploy doc — and the copies had already drifted: the doc's port list and the
# image's disagreed, leaving the login page answering plain HTTP past the
# certificate (#2281 review C1). All three now enter here.
#
# Two phases, because a snapshot-based image splits them:
#   --machine-only  IP-independent, safe to bake into a disk image (packages,
#                   firewall unit). The Packer bakery calls this, and it exits
#                   without installing Trinity.
#   --site-only     what only a real instance knows: its own address — hence the
#                   Caddyfile, the certificate and the .env keys. Packer's first
#                   boot calls this, once per droplet, and continues into the
#                   normal install.
#   (neither)       both, in order: a doc-driven install on a fresh droplet.
#   --refresh-ip    re-apply the address-dependent half of --site-only when the
#                   metadata IP no longer matches /etc/trinity/public-ip (an EC2
#                   stop/start, a late Elastic IP), recreate the backend, and
#                   exit. Never the install: no pull, no image-tag resolution.
#                   Silent when nothing changed. Run by trinity-ip-refresh.timer.
#
# OFF by default, and it must stay inert on a developer laptop — it installs
# system packages, resets ufw and claims :80/:443. The guard is root + Linux + a
# reachable cloud metadata service, which no laptop satisfies.
PROVISION=0
PROVISION_PHASE=both
PROVISION_CLOUD=""
PROVISION_PROVENANCE=""
# #4149: replace a Caddyfile this script did not write (see
# provision_caddyfile_is_ours), and print the render instead of writing it.
CADDY_OVERWRITE="${TRINITY_CADDY_OVERWRITE:-0}"
CADDY_DRY_RUN=0
_pargs=("$@")
_pi=0
while [ "$_pi" -lt "${#_pargs[@]}" ]; do
    case "${_pargs[$_pi]}" in
        --provision)    PROVISION=1 ;;
        --machine-only) PROVISION_PHASE=machine ;;
        --site-only)    PROVISION_PHASE=site ;;
        --caddy-only)   PROVISION_PHASE=caddy ;;
        --refresh-ip)   PROVISION_PHASE=refresh ;;
        --caddy-overwrite) CADDY_OVERWRITE=1 ;;
        --dry-run)      CADDY_DRY_RUN=1 ;;
        --cloud)        _pi=$((_pi + 1)); PROVISION_CLOUD="${_pargs[$_pi]:-}" ;;
        --cloud=*)      PROVISION_CLOUD="${_pargs[$_pi]#*=}" ;;
        --provenance)   _pi=$((_pi + 1)); PROVISION_PROVENANCE="${_pargs[$_pi]:-}" ;;
        --provenance=*) PROVISION_PROVENANCE="${_pargs[$_pi]#*=}" ;;
    esac
    _pi=$((_pi + 1))
done
# #4149 review: only the Caddy-only render honours --dry-run. Anywhere else it
# would be silently ignored and the run would pull, `compose up` or rewrite .env
# for real, so it is refused instead.
if [ "$CADDY_DRY_RUN" = "1" ] && { [ "$PROVISION" != "1" ] || [ "$PROVISION_PHASE" != "caddy" ]; }; then
    echo "❌ --dry-run is supported only with --provision --caddy-only (it previews the Caddyfile; nothing else is simulated)." >&2
    exit 1
fi

# Caddy is PINNED and the floor is load-bearing rather than hygiene: the whole
# no-domain HTTPS story rests on a Let's Encrypt certificate for a BARE IP, and
# Caddy could not issue one until v2.11.3 (caddyserver/caddy#7399 — v2.10.0
# fails outright with "subject '<ip>' cannot have public IP certificate").
# Deliberately NOT `apt-mark hold`: forward versions carry the fix, and a hold
# would block security updates for the life of the machine.
PROVISION_CADDY_VERSION="2.11.4"
PROVISION_CADDY_MIN_VERSION="2.11.3"

provision_die() { echo "❌ --provision: $1" >&2; exit 1; }

# The only thing that actually differs between clouds is where the instance's
# own public address is published — one line per cloud, not a provider
# abstraction for a single string.
provision_metadata_ip() {
    case "$PROVISION_CLOUD" in
        digitalocean)
            curl -fsS --max-time 10 \
                http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address 2>/dev/null
            ;;
        vultr)
            # Vultr's plain-text VALUE endpoint, deliberately not `/v1.json`:
            # this runs as the "am I on a cloud VM" guard BEFORE provision_machine
            # installs anything, so it may depend on nothing but curl. Vultr's own
            # image happens to ship jq too, but that is the image's choice and not
            # a contract this guard should rest on. The service takes no
            # authentication and no header. Interface 0 is the public one —
            # verified live (`network-type` reads `public`, and a stock instance
            # has exactly one interface), and the rule cloud-init's own Vultr
            # datasource uses.
            curl -fsS --max-time 10 \
                http://169.254.169.254/v1/interfaces/0/ipv4/address 2>/dev/null
            ;;
        aws) provision_aws_imds meta-data/public-ipv4 ;;
    esac
}

# One read from EC2's metadata service (#3004). IMDSv2: a session token first,
# then the read carrying it. The Trinity AMI, and any instance launched with
# IMDSv2 required, refuses a token-less GET. `public-ipv4` answers 404 when the
# instance has no public address, so the read comes back empty.
provision_aws_imds() {
    local token
    token="$(curl -fsS --max-time 5 -X PUT \
        -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
        http://169.254.169.254/latest/api/token 2>/dev/null)" || return 1
    [ -n "$token" ] || return 1
    curl -fsS --max-time 5 -H "X-aws-ec2-metadata-token: ${token}" \
        "http://169.254.169.254/latest/$1" 2>/dev/null
}

# "Is this a fresh cloud VM, not somebody's laptop?" On DigitalOcean the public
# address answering is the proof. On AWS it cannot be: an instance in a subnet
# without a public IPv4 is still an EC2 instance, and it deserves the message
# naming its real problem (provision_public_ip) rather than "not an aws
# instance". Nothing on a laptop answers on 169.254.169.254 either way.
provision_on_cloud() {
    case "$PROVISION_CLOUD" in
        aws) [ -n "$(provision_aws_imds meta-data/instance-id || true)" ] ;;
        *)   [ -n "$(provision_metadata_ip || true)" ] ;;
    esac
}

# The instance's public address, or a stop naming why there is none. Called in
# a command substitution, so the caller exits on its status.
provision_public_ip() {
    local ip
    ip="$(provision_metadata_ip || true)"
    if [ -n "$ip" ]; then
        printf '%s' "$ip"
        return 0
    fi
    case "$PROVISION_CLOUD" in
        aws) provision_die "this EC2 instance has no public IPv4 address. Launch it in a subnet that auto-assigns one, or attach an Elastic IP, then re-run." ;;
        *)   provision_die "could not read this instance's public IP from the ${PROVISION_CLOUD} metadata service." ;;
    esac
}

# Default provenance per cloud (#2380). The card that teaches an operator to put
# a domain in front of a bare-IP instance is gated on WHERE the install came
# from, never on TLS state — the managed fleet runs plain HTTP behind a tunnel
# and must never see it. A doc-driven DigitalOcean install honestly IS a
# DigitalOcean install, so it records its own value rather than a generic one.
provision_default_provenance() {
    case "$PROVISION_CLOUD" in
        digitalocean) echo "do-script" ;;
        aws)          echo "aws-script" ;;
        *)            echo "script" ;;
    esac
}

# Every apt call here goes through this, because provision_machine runs at FIRST
# BOOT on an imageless install (#2282) and Ubuntu's own apt-daily /
# unattended-upgrades units hold the dpkg lock right then. A non-interactive
# apt-get does not wait for it, so it exits 100 under `set -e` and the install
# dies before Docker is installed — intermittently, which reads as a flake.
# The Packer bakery sidesteps this with `cloud-init status --wait` before the
# build's first apt; that remedy is unavailable to a script cloud-init is
# itself running, hence the timeout.
provision_apt() { apt-get -o DPkg::Lock::Timeout=600 "$@"; }

provision_machine() {
    echo "→ Installing Docker, Caddy ${PROVISION_CADDY_VERSION} and the host firewall..."
    export DEBIAN_FRONTEND=noninteractive
    provision_apt update -q
    # NOT iptables-persistent: ufw declares `Breaks: iptables-persistent`, so apt
    # resolves that install by silently REMOVING ufw. The DOCKER-USER rules are
    # persisted by trinity-docker-firewall.service instead, which is the better
    # mechanism anyway — DOCKER-USER does not exist until Docker creates it, so
    # restoring saved rules at boot is racy.
    provision_apt install -y -q ca-certificates curl gnupg git jq ufw

    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
        | gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        > /etc/apt/sources.list.d/docker.list

    # Cloudsmith's own list line already carries a signed-by=, so do not add a
    # second one.
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
        | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
        > /etc/apt/sources.list.d/caddy-stable.list

    provision_apt update -q
    provision_apt install -y -q docker-ce docker-ce-cli containerd.io \
        docker-buildx-plugin docker-compose-plugin "caddy=${PROVISION_CADDY_VERSION}"
    systemctl enable --now docker

    # Assert the floor rather than trusting the pin: the pin can be edited, the
    # repo can drop a version, and `caddy upgrade` can move it on a live box.
    local _caddy
    _caddy="$(caddy version | head -1 | sed 's/^v//' | cut -d' ' -f1)"
    if [ "$(printf '%s\n%s\n' "$PROVISION_CADDY_MIN_VERSION" "$_caddy" | sort -V | head -1)" \
         != "$PROVISION_CADDY_MIN_VERSION" ]; then
        provision_die "caddy ${_caddy} is below ${PROVISION_CADDY_MIN_VERSION}, which cannot issue Let's Encrypt IP certificates (caddyserver/caddy#7399)."
    fi
    echo "   Caddy ${_caddy} (floor ${PROVISION_CADDY_MIN_VERSION}) — IP certificates supported."
    # Caddy owns :80/:443 but is configured by the SITE phase, which needs the
    # instance's own IP. A Caddy started now with the packaged default would race
    # that and take a certificate for the wrong name.
    systemctl stop caddy || true

    # ufw governs HOST ports only. It does NOT govern Docker-published ports —
    # Docker inserts its rules ahead of ufw's chain, so `ufw deny 8000` on a box
    # publishing 8000:8000 is silently inert. That gap is closed separately, by
    # docker-firewall.sh.
    ufw --force reset >/dev/null
    ufw default deny incoming >/dev/null
    ufw default allow outgoing >/dev/null
    ufw allow 22/tcp >/dev/null
    ufw allow 80/tcp >/dev/null
    ufw allow 443/tcp >/dev/null
    ufw --force enable

    # The unit runs the script from wherever this checkout lives, so a doc
    # install and a Packer image share one copy of the rules rather than the
    # image carrying its own.
    local _fw="${PWD}/scripts/deploy/docker-firewall.sh"
    [ -x "$_fw" ] || provision_die "missing ${_fw} — is this a Trinity checkout?"
    cat > /etc/systemd/system/trinity-docker-firewall.service <<UNIT
[Unit]
Description=Trinity: drop internet access to Docker-published container ports
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${_fw}

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    # Never fatal: a machine that boots without the rule and SAYS so beats one
    # that refuses to finish installing.
    systemctl enable --now trinity-docker-firewall.service \
        || echo "⚠️  DOCKER-USER rules not applied — container ports may be public. Re-run: ${_fw}" >&2
}

# Which source addresses may reach Trinity over plain HTTP, from
# PRIVATE_NETWORK_CIDRS in .env. Empty (the default) renders no rule at all.
#
# Source address, never the Host header: a header is supplied by the caller, so
# matching on it would let anyone on the internet send `Host: 100.64.0.1` to
# port 80 and be served the login page in cleartext, having bypassed the HTTPS
# redirect. A source address cannot be forged into a completed TCP handshake.
provision_private_cidrs() {
    local raw="${1:-}" token out=()
    for token in $raw; do
        case "$token" in
            0.0.0.0/0|::/0)
                echo "⚠️  PRIVATE_NETWORK_CIDRS: refusing '${token}' — that is the whole internet, not a private network." >&2
                return 1 ;;
            */*) ;;
            *)
                echo "⚠️  PRIVATE_NETWORK_CIDRS: ignoring '${token}' — expected CIDR notation, e.g. 100.64.0.0/10." >&2
                continue ;;
        esac
        case "$token" in
            *[!0-9a-fA-F:./]*)
                echo "⚠️  PRIVATE_NETWORK_CIDRS: ignoring '${token}' — not an address range." >&2
                continue ;;
        esac
        out+=("$token")
    done
    printf '%s' "${out[*]-}"
}

# Renders /etc/caddy/Caddyfile and reloads Caddy. Split out of provision_site so
# `--caddy-only` can re-render after PRIVATE_NETWORK_CIDRS changes: the site
# phase also rewrites FRONTEND_URL and TRINITY_INSTALL_SOURCE, so re-running it
# to pick up one variable would silently re-stamp a marketplace droplet's
# provenance as a doc-driven install.
#
# The file is Trinity's, rewritten on every upgrade (#4149). An operator's own
# sites go in /etc/caddy/Caddyfile.d/*.caddy, which the render imports and never
# touches. A live Caddyfile someone else edited is never replaced without
# --caddy-overwrite (provision_caddyfile_is_ours, which also recognises the
# apt package's unedited default, so first boot replaces it). Whether a file is
# replaceable is read off the FILE, never off which caller is rendering.
provision_caddyfile() {
    local ip="$1" provenance="$2" _do_header="" _private="" _private_block="" _auto_https=""
    local _target _t_port _t_proxy=0 _rp_site _rp_private _ts_global="" _ts_site=""

    # Which web listener Caddy proxies to (trinity-enterprise#873). Chosen by a
    # LIVE probe on every render — first boot, --caddy-only, the IP refresh and
    # the post-upgrade re-render alike — so a checkout ahead of the running web
    # image can never point Caddy at a listener that is not there.
    _target="$(provision_caddy_target)"
    _t_port="${_target% *}"
    [ "${_target#* }" = "proxy" ] && _t_proxy=1
    _rp_site="$(provision_reverse_proxy_block '    ' "$_t_port" "$_t_proxy")"
    _rp_private="$(provision_reverse_proxy_block '        ' "$_t_port" "$_t_proxy")"

    # Rule 10 of DigitalOcean's 1-Click build standard specifies this header on
    # the reverse-proxy block, and their own catalog apps ship it (openclaw's
    # Caddyfile sets it to "openclaw"). It is how a marketplace-originated
    # install identifies itself to DigitalOcean — so it is keyed on the
    # marketplace provenance, not on the cloud: the doc-driven install on the
    # same cloud did not originate from the catalog.
    if [ "$provenance" = "do-marketplace" ]; then
        _do_header='header X-DO-MARKETPLACE "trinity"'
    fi

    # A private network already encrypts the transport, so TLS in front of it
    # buys nothing — and cannot be obtained anyway: tailnet addresses live in
    # carrier-grade NAT space, which no public CA will validate. Without this
    # block an operator who moves the instance onto a VPN and closes 80/443 has
    # shell access and no URL to browse: every site here is matched by hostname,
    # and a private address matches neither the public IP nor the saved domain.
    _private="$(provision_private_cidrs "$(env_value PRIVATE_NETWORK_CIDRS)")" || return 1
    if [ -n "$_private" ]; then
        _private_block="$(cat <<PRIVATE
    @private remote_ip ${_private}
    handle @private {
        encode gzip
        ${_rp_private}
    }
    handle {
        redir https://{host}{uri} 308
    }
PRIVATE
)"
        # Caddy's automatic redirects for the on-demand wildcard are routed by
        # host pattern and run ahead of this block, and `*.*.*.*` matches a
        # dotted IP, so they would redirect `http://<private-ip>` before
        # @private sees it. With them off this block is the only route on :80;
        # its fallback keeps their 308. Caddy answers ACME HTTP challenges
        # ahead of every route regardless. The leading newline keeps the unset
        # render byte-identical, so the unchanged-file check below still holds.
        _auto_https=$'\n    auto_https disable_redirects'
        echo "→ Caddy: serving plain HTTP to ${_private} (private network)."
    else
        _private_block="    redir https://{host}{uri} permanent"
    fi

    # The tailnet switch (trinity-enterprise#1456): `tailscale serve` publishes the instance on its
    # owner's own tailnet through a loopback-only site here, and Caddy trusts serve's
    # X-Forwarded-For on that listener alone, so the backend sees the visitor's tailnet address
    # (the private-access proof). Nothing but a process on this host reaches 127.0.0.1. Both
    # pieces are absent unless TRINITY_TAILNET_SWITCH=1, keeping the unset render byte-identical.
    if tailnet_switch_on; then
        _ts_global="$(printf '\n    servers 127.0.0.1:%s {\n        trusted_proxies static 127.0.0.1/32\n    }' "$TAILNET_SERVE_PORT")"
        _ts_site="$(printf '\nhttp://:%s {\n    bind 127.0.0.1\n    encode gzip\n    %s\n}\n' "$TAILNET_SERVE_PORT" "$_rp_site")"
    fi

    # Render beside the live file, never over it. Caddy keeps a bad config
    # only in memory until the next restart; an invalid file on disk with the
    # unit enabled takes the site down on the next reboot.
    # No-SNI clients (curl and every browser, when the URL is an IP address)
    # must get the IP certificate. Caddy chooses the TLS automation policy from
    # the ClientHello's raw ServerName, BEFORE default_sni is applied, and an
    # empty name matches any policy that has no subjects — so a bare `https://`
    # on-demand site captured them and asked the backend about the IP, which it
    # refuses. On a cloud whose public IP is NATed (EC2) that is every visit. So:
    # `default_sni` names the IP, and the on-demand site lists hostname
    # wildcards (one `*` per label, 2 to 6 labels), which an empty name cannot
    # match. Both are needed; each alone still fails (reproduced on 2.11.4).
    # ponytail: domains deeper than 6 labels get no on-demand certificate; add
    # another `*.` pattern if one ever needs it.
    cat > /etc/caddy/Caddyfile.new <<CADDY
# Written by Trinity's start.sh and rewritten on every upgrade: edits here are
# lost. Put your own sites in /etc/caddy/Caddyfile.d/<name>.caddy instead.
{
    acme_ca https://acme-v02.api.letsencrypt.org/directory
    default_sni ${ip}
    on_demand_tls {
        ask http://127.0.0.1:8000/api/public/tls-allowed
    }${_auto_https}${_ts_global}
}

https://${ip} {
    tls {
        issuer acme {
            profile shortlived
        }
    }
    encode gzip

    # Streaming endpoints must not be buffered: the Workspace reads execution
    # logs over SSE (GET /api/executions/{id}/stream).
    ${_rp_site}
    ${_do_header}
}

https://*.*, https://*.*.*, https://*.*.*.*, https://*.*.*.*.*, https://*.*.*.*.*.* {
    tls {
        on_demand
    }
    encode gzip
    ${_rp_site}
}

http:// {
${_private_block}
}
${_ts_site}
import /etc/caddy/Caddyfile.d/*.caddy
CADDY

    # Validate before reloading. A malformed Caddyfile does not degrade the web
    # server, it stops it — and on a box reached only over the network that is
    # indistinguishable from bricking it.
    if ! caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile.new >/dev/null 2>&1; then
        echo "❌ Generated Caddyfile is invalid — leaving the running config alone." >&2
        caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile.new >&2 || true
        rm -f /etc/caddy/Caddyfile.new
        return 1
    fi
    # A new file takes the caller's umask, and the 1-Click first boot runs with
    # 077: a 0600 root file the `caddy` service user cannot read, so the restart
    # fails and the droplet never serves. It holds no secrets.
    chmod 0644 /etc/caddy/Caddyfile.new
    if [ "$CADDY_DRY_RUN" = "1" ]; then
        echo "--- /etc/caddy/Caddyfile as it would be written (dry run, nothing changed) ---"
        cat /etc/caddy/Caddyfile.new
        echo "--- end ---"
        if ! provision_caddyfile_is_ours; then
            echo "Would REFUSE: the live /etc/caddy/Caddyfile has been edited since Trinity wrote it. Move your own"
            echo "sites to /etc/caddy/Caddyfile.d/<name>.caddy, then re-run with --caddy-overwrite."
        fi
        provision_caddy_dropins_readable || echo "Would REFUSE: see the unreadable Caddyfile.d entries above."
        rm -f /etc/caddy/Caddyfile.new
        return 0
    fi
    # Someone else's file: say so and keep it serving (#4149). An upgrade that
    # silently dropped an operator's site took their hostname down.
    if ! provision_caddyfile_writable; then
        rm -f /etc/caddy/Caddyfile.new
        return 1
    fi
    if ! provision_caddyfile_is_ours; then
        # --caddy-overwrite (provision_caddyfile_writable refused without it).
        if ! cp -p /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak-$(date +%Y%m%d-%H%M%S)"; then
            rm -f /etc/caddy/Caddyfile.new
            echo "❌ Could not back up the edited /etc/caddy/Caddyfile, so it was NOT replaced." >&2
            return 1
        fi
        echo "→ Caddy: replacing an edited Caddyfile (--caddy-overwrite); the old one is kept beside it as Caddyfile.bak-*."
    fi
    # The operators' directory: an empty glob is valid, but its home should
    # exist — explicitly 0755, since a first boot under umask 077 would make a
    # directory the `caddy` user cannot traverse.
    [ -d /etc/caddy/Caddyfile.d ] || install -d -m 0755 /etc/caddy/Caddyfile.d
    # Unchanged and already running: leave Caddy alone. A refresh that keeps
    # failing at the backend step re-renders the same file every five minutes,
    # and a restart drops every live connection, SSE streams included. A
    # stopped Caddy (the machine phase stops it) is still started.
    if cmp -s /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile && systemctl is-active --quiet caddy; then
        rm -f /etc/caddy/Caddyfile.new
        provision_caddyfile_record
        # The file is the same, but an operator's drop-in may be new or edited:
        # the import is read only when Caddy loads its config, so reload (no
        # dropped connections) rather than leave it unloaded (#4149 review).
        if [ "$(provision_caddy_dropins_digest)" != "$(cat /etc/caddy/Caddyfile.d.trinity-sha256 2>/dev/null)" ]; then
            systemctl reload caddy
            echo "→ Caddy: reloaded for a changed /etc/caddy/Caddyfile.d."
        fi
        provision_caddy_dropins_record
        return 0
    fi
    mv -f /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile
    provision_caddyfile_record
    provision_caddy_dropins_record
    systemctl enable caddy
    systemctl restart caddy
}

# May this render replace the live Caddyfile? Says why on stderr when not.
# Checked by provision_caddyfile before it writes, and by provision_apply_ip
# BEFORE it touches .env, so a refusal never half-applies a new address.
provision_caddyfile_writable() {
    if ! provision_caddyfile_is_ours && [ "$CADDY_OVERWRITE" != "1" ]; then
        {
            echo "❌ /etc/caddy/Caddyfile has been edited since Trinity wrote it, so it was NOT replaced:"
            echo "   replacing it would drop whatever was added. The running config is untouched."
            echo "   Move your own site blocks to /etc/caddy/Caddyfile.d/<name>.caddy (imported, never"
            echo "   rewritten), then re-run with --caddy-overwrite; the current file is kept as a backup."
            echo "   Preview the new file first: ./scripts/deploy/start.sh --provision --cloud <cloud> --caddy-only --dry-run"
        } >&2
        return 1
    fi
    provision_caddy_dropins_readable
}

# The operators' directory, and whether the `caddy` service user can read what
# is in it. root's `caddy validate` reads anything, so an unreadable drop-in
# passes validation and then fails the restart as `caddy` — the site down. The
# 1-Click first boot runs under umask 077, which made a `mkdir`ed directory 0700.
provision_caddy_dropins_readable() {
    local d=/etc/caddy/Caddyfile.d f bad=""
    [ -d "$d" ] || return 0   # created 0755 by provision_caddyfile, after this check
    for f in "$d" "$d"/*.caddy; do
        [ -e "$f" ] || continue
        if [ "$(id -u)" = "0" ] && id caddy >/dev/null 2>&1 && command -v runuser >/dev/null 2>&1; then
            if [ -d "$f" ]; then runuser -u caddy -- test -x "$f" -a -r "$f"; else runuser -u caddy -- test -r "$f"; fi \
                || bad="${bad} ${f}"
        elif [ -d "$f" ]; then
            [ -n "$(find "$f" -maxdepth 0 -perm -0005)" ] || bad="${bad} ${f}"
        else
            [ -n "$(find "$f" -maxdepth 0 -perm -0004)" ] || bad="${bad} ${f}"
        fi
    done
    [ -z "$bad" ] && return 0
    {
        echo "❌ The caddy service user cannot read:${bad}"
        echo "   Caddy would fail to start with them, so nothing was changed. Fix with:"
        echo "   chmod 0755 ${d}; chmod 0644 ${d}/*.caddy"
    } >&2
    return 1
}

provision_caddy_dropins_digest() {
    local d=/etc/caddy/Caddyfile.d f
    for f in "$d"/*.caddy; do
        [ -e "$f" ] || continue
        printf '%s\n' "$f"
        cat "$f"
    done | sha256sum | cut -d' ' -f1
}

provision_caddy_dropins_record() {
    provision_caddy_dropins_digest > /etc/caddy/Caddyfile.d.trinity-sha256
}

# The checksum of the Caddyfile this script last wrote, so the next render can
# tell its own file from one an operator has since edited (#4149).
provision_caddyfile_record() {
    sha256sum /etc/caddy/Caddyfile | cut -d' ' -f1 > /etc/caddy/Caddyfile.trinity-sha256
}

# Is the live Caddyfile replaceable? No file: yes. A recorded checksum (written
# since #4149): it must match. No record: it must be either the apt package's
# unedited default (first boot) or a file made ONLY of lines Trinity has ever
# rendered (every pre-#4149 install), in Trinity's top-level shape. Any other
# line — a hostname site, an `http://<ip>` block, a matcher inside Trinity's
# own `http://` block, a global option such as `email` — is an operator's, and
# replacing the file would drop it.
provision_caddyfile_is_ours() {
    local live=/etc/caddy/Caddyfile record=/etc/caddy/Caddyfile.trinity-sha256
    [ -e "$live" ] || return 0
    if [ -s "$record" ]; then
        [ "$(sha256sum "$live" | cut -d' ' -f1)" = "$(cat "$record")" ]
        return
    fi
    provision_caddyfile_is_packaged_default "$live" && return 0
    awk '
        BEGIN {
            ip   = "[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+"
            cidr = "[0-9.:/a-fA-F]+"
            n = 0
            # Every line the render (and its reverse-proxy and private blocks)
            # has produced, comments and indentation stripped.
            ok[n++] = "\\{"; ok[n++] = "\\}"
            ok[n++] = "acme_ca https://acme-v02\\.api\\.letsencrypt\\.org/directory"
            ok[n++] = "default_sni " ip
            ok[n++] = "on_demand_tls \\{"
            ok[n++] = "ask http://127\\.0\\.0\\.1:8000/api/public/tls-allowed"
            ok[n++] = "auto_https disable_redirects"
            ok[n++] = "https://" ip " \\{"
            ok[n++] = "https:// \\{"
            ok[n++] = "http:// \\{"
            ok[n++] = "https://\\*\\.\\*(, https://(\\*\\.)+\\*)* \\{"
            ok[n++] = "tls \\{"; ok[n++] = "issuer acme \\{"; ok[n++] = "profile shortlived"
            ok[n++] = "on_demand"; ok[n++] = "encode gzip"
            ok[n++] = "reverse_proxy 127\\.0\\.0\\.1:[0-9]+ \\{"; ok[n++] = "flush_interval -1"
            ok[n++] = "transport http \\{"; ok[n++] = "proxy_protocol v2"
            ok[n++] = "keepalive off"; ok[n++] = "versions 1\\.1"
            ok[n++] = "header X-DO-MARKETPLACE \"trinity\""
            ok[n++] = "@private remote_ip " cidr "( " cidr ")*"
            ok[n++] = "handle @private \\{"; ok[n++] = "handle \\{"
            ok[n++] = "redir https://\\{host\\}\\{uri\\} (permanent|308)"
            ok[n++] = "import [^ ]*Caddyfile\\.d/\\*\\.caddy"
            # The tailnet switch (trinity-enterprise#1456)
            ok[n++] = "servers 127\\.0\\.0\\.1:[0-9]+ \\{"; ok[n++] = "trusted_proxies static 127\\.0\\.0\\.1/32"
            ok[n++] = "http://:[0-9]+ \\{"; ok[n++] = "bind 127\\.0\\.0\\.1"
        }
        { line = $0; sub(/#.*/, "", line); gsub(/^[ \t]+|[ \t]+$/, "", line) }
        line == "" { next }
        {
            known = 0
            for (i = 0; i < n; i++) if (line ~ ("^" ok[i] "$")) { known = 1; break }
            if (!known) foreign = 1
        }
        depth == 0 && line != "}" {
            if (line !~ ("^(\\{|https://(" ip ")? \\{|http:// \\{|http://:[0-9]+ \\{|https://\\*\\.\\*(, https://(\\*\\.)+\\*)* \\{|import [^ ]*Caddyfile\\.d/\\*\\.caddy)$")) foreign = 1
        }
        { o = gsub(/\{/, "{", line); c = gsub(/\}/, "}", line); depth += o - c }
        END { exit foreign }
    ' "$live"
}

# The apt package's own /etc/caddy/Caddyfile, unedited: a `:80` file_server of
# /usr/share/caddy and nothing else (its comments aside). First boot replaces it.
provision_caddyfile_is_packaged_default() {
    [ "$(sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e '/^$/d' "$1" | tr '\n' '|')" \
        = ':80 {|root * /usr/share/caddy|file_server|}|' ]
}

# The protected web listener's loopback port (trinity-enterprise#873): shell
# over .env, as compose resolves it; 18082 by default. Empty when invalid.
provision_proxy_port() {
    local port="${CADDY_PROXY_PORT:-$(env_value CADDY_PROXY_PORT)}"
    port="${port:-18082}"
    case "$port" in ''|*[!0-9]*) return 0 ;; esac
    [ "$port" -ge 1 ] && [ "$port" -le 65535 ] && printf '%s' "$port"
    return 0
}

# Does the RUNNING web container publish its PROXY-protocol listener on this
# loopback port, and does that listener answer? Both, live: an older web image
# has no such listener, and pointing Caddy at it would take the site down.
provision_proxy_listener_published() {
    docker port trinity-frontend 8082/tcp 2>/dev/null | grep -qx "127.0.0.1:${1}"
}
provision_proxy_listener_ready() {
    local port="$1"
    provision_proxy_listener_published "$port" || return 1
    ./scripts/deploy/probe-proxy-listener.sh "$port" >/dev/null 2>&1
}

# Wait up to $2 seconds (default 90) for the protected listener on port $1, the
# same budget the ordinary listener gets. A recreated web container publishes
# 8081 before its PROXY listener answers, so a short grace loses that race and
# Caddy stays on the plain listener until the next start.sh run (#4541).
provision_wait_for_proxy_listener() {
    local port="$1" deadline=$(( $(date +%s) + ${2:-90} ))
    [ -n "$port" ] || return 1
    until provision_proxy_listener_ready "$port"; do
        [ "$(date +%s)" -lt "$deadline" ] || return 1
        sleep 2
    done
}

# Prints "<port> proxy" when Caddy should pass client addresses over PROXY
# protocol to the protected listener, else "8081 plain" — the ordinary listener,
# exactly as every install before trinity-enterprise#873 rendered it.
provision_caddy_target() {
    local port tries=3
    port="$(provision_proxy_port)"
    # One failed probe does not decide the listener for the life of the install
    # (#5150): a published listener is asked up to three times, a second apart.
    # A web container that does not publish it is never asked again — an older
    # image has no such listener, and no retry makes one.
    while [ -n "$port" ]; do
        if provision_proxy_listener_ready "$port"; then
            printf '%s proxy' "$port"
            return 0
        fi
        tries=$((tries - 1))
        [ "$tries" -gt 0 ] && provision_proxy_listener_published "$port" || break
        sleep 1
    done
    {
        echo "⚠️  Caddy: the web container's PROXY-protocol listener (127.0.0.1:${port:-<invalid CADDY_PROXY_PORT>}) is not"
        echo "    answering, so Caddy uses the ordinary listener (127.0.0.1:8081). Trinity is served"
        echo "    normally, but visitors' addresses are NOT yet passed through: audit entries and"
        echo "    per-client limits record the proxy's address instead. On first boot this is"
        echo "    expected — start.sh switches over once the stack is up. Otherwise the web image is"
        echo "    older than this checkout: set TRINITY_IMAGE_TAG to this release and re-run"
        echo "    ./scripts/deploy/start.sh --hosted, which switches automatically when it answers."
    } >&2
    printf '8081 plain'
}

# One `reverse_proxy` block. `pad` is the indentation of the block's own line;
# the PROXY transport is added only for the protected listener. keepalive off:
# a PROXY header describes a CONNECTION, so a reused upstream connection would
# attribute one client's requests to another.
provision_reverse_proxy_block() {
    local pad="$1" port="$2" proxy="$3"
    printf 'reverse_proxy 127.0.0.1:%s {\n%s    flush_interval -1\n' "$port" "$pad"
    if [ "$proxy" = "1" ]; then
        printf '%s    transport http {\n' "$pad"
        printf '%s        proxy_protocol v2\n' "$pad"
        printf '%s        keepalive off\n' "$pad"
        printf '%s        versions 1.1\n' "$pad"
        printf '%s    }\n' "$pad"
    fi
    printf '%s}' "$pad"
}

# --- The tailnet switch (trinity-enterprise#1456) ------------------------------
# Lets the instance's owner move it onto their own Tailscale tailnet from the private-access panel.
# The backend cannot run tailscale on the host, so it asks: one word in
# <data>/tailnet-request/request starts scripts/deploy/tailnet-switch.sh as root through a systemd
# path unit, and the answer comes back in <data>/tailnet-state/state.json. Installed only where
# TRINITY_TAILNET_SWITCH=1 (provisioning sets it for self-serve spares; a person running this by
# hand is asked); set to anything else on a later run, the units are removed again.
TAILNET_SERVE_PORT=18090
TAILNET_SWITCH_UNIT=/etc/systemd/system/trinity-tailnet-switch

tailnet_switch_on() { [ "$(env_value TRINITY_TAILNET_SWITCH)" = "1" ]; }

tailnet_switch_ask() {
    local answer=""
    [ -n "$(env_value TRINITY_TAILNET_SWITCH)" ] && return 0
    [ "$UNATTENDED" = "1" ] && return 0
    printf 'Install the private-access tailnet switch? It lets the owner move this instance onto their own Tailscale tailnet from the private-access panel. [y/N] '
    read -r answer || true
    case "$answer" in
        y|Y|yes|YES) set_env_key TRINITY_TAILNET_SWITCH 1 ;;
        *)           set_env_key TRINITY_TAILNET_SWITCH 0 ;;
    esac
}

provision_tailnet_switch() {
    local data
    if ! tailnet_switch_on; then
        if [ -e "${TAILNET_SWITCH_UNIT}.path" ]; then
            systemctl disable --now trinity-tailnet-switch.path >/dev/null 2>&1 || true
            rm -f "${TAILNET_SWITCH_UNIT}.path" "${TAILNET_SWITCH_UNIT}.service"
            systemctl daemon-reload
            echo "→ Tailnet switch removed (TRINITY_TAILNET_SWITCH is not 1)."
        fi
        return 0
    fi
    data="${TRINITY_DATA_PATH:-$(env_value TRINITY_DATA_PATH)}"
    data="${data:-./trinity-data}"
    data="$(cd "$data" 2>/dev/null && pwd)" || { echo "⚠️  Tailnet switch not installed: no data directory." >&2; return 0; }
    install -d -o 1000 -g 1000 -m 0755 "$data/tailnet-request"
    install -d -o root -g root -m 0755 "$data/tailnet-state"
    cat > "${TAILNET_SWITCH_UNIT}.path" <<UNIT
[Unit]
Description=Trinity: a tailnet switch request from the backend (trinity-enterprise#1456)

[Path]
PathExists=${data}/tailnet-request/request
Unit=trinity-tailnet-switch.service

[Install]
WantedBy=multi-user.target
UNIT
    cat > "${TAILNET_SWITCH_UNIT}.service" <<UNIT
[Unit]
Description=Trinity: move this instance between tailnets (trinity-enterprise#1456)
After=tailscaled.service caddy.service

[Service]
Type=oneshot
Environment=TAILNET_SERVE_PORT=${TAILNET_SERVE_PORT}
ExecStart="${PWD}/scripts/deploy/tailnet-switch.sh" "${data}"
# A join waits up to 30 minutes for the owner to use the login link, 30 more once it is shown to them, and
# 30 more for HTTPS certificates to be switched on (trinity-enterprise#1548).
TimeoutStartSec=110min
UNIT
    systemctl daemon-reload
    systemctl enable --now trinity-tailnet-switch.path >/dev/null \
        || echo "⚠️  trinity-tailnet-switch.path not enabled — private access cannot move this instance." >&2
    echo "→ Tailnet switch installed (requests in ${data}/tailnet-request)."
    command -v tailscale >/dev/null 2>&1 \
        || echo "⚠️  tailscale is not installed on this host: every private-access request will be answered with an error." >&2
}

provision_site() {
    local ip provenance
    mkdir -p /etc/trinity
    chmod 0700 /etc/trinity

    # Everything that needs no address first, so a missing address below
    # leaves only the address-dependent half to finish.
    [ -f .env ] || cp .env.example .env
    provenance="${PROVISION_PROVENANCE:-$(provision_default_provenance)}"
    # FRONTEND_PORT moves the SPA off :80 so Caddy can own 80/443 in front of it.
    set_env_key FRONTEND_PORT 8081
    # ...and only Caddy, on this host, needs to reach it (trinity-enterprise#873).
    set_env_key FRONTEND_BIND_ADDRESS 127.0.0.1
    # The MCP server's raw :8080 likewise: off-box MCP clients use the web
    # door's /mcp (trinity-enterprise#1101). A --hosted upgrade never moves it.
    set_env_key MCP_BIND_ADDRESS 127.0.0.1
    # Agent SSH ports likewise: the provisioned firewall already drops off-box
    # traffic to them, and the binding says so honestly (trinity-enterprise#1168).
    set_env_key AGENT_SSH_BIND_ADDRESS 127.0.0.1
    set_env_key TRINITY_INSTALL_SOURCE "$provenance"
    if [ -n "${TRINITY_IMAGE_TAG:-}" ]; then
        set_env_key TRINITY_IMAGE_TAG "$TRINITY_IMAGE_TAG"
    fi
    provision_default_admin_source
    provision_setup_claim
    tailnet_switch_ask

    # No public address yet (an EC2 subnet that assigns none, an Elastic IP
    # still to come). On the Marketplace path nobody has a shell to re-run this,
    # so the refresh timer is installed anyway and /etc/trinity/site-pending
    # tells it to finish the site phase, and the install, once an address
    # appears (see the refresh block below).
    if ! ip="$(provision_public_ip)"; then
        provision_refresh_units
        : > /etc/trinity/site-pending
        provision_die "setup will finish by itself within five minutes of this instance getting a public IPv4 address."
    fi
    provision_apply_ip "$ip" "$provenance"
    echo "$ip" > /etc/trinity/public-ip
    rm -f /etc/trinity/site-pending
    provision_refresh_units
    provision_tailnet_switch
}

# Everything in the host config that depends on the instance's public address,
# in one place, so first boot and the refresh timer (provision_refresh_apply)
# cannot disagree about what "apply a new address" means. It does NOT record the
# address in /etc/trinity/public-ip: each caller does that last, once everything
# it depends on succeeded, so a failed refresh is retried on the next tick.
#
# With a third argument (the previous address), FRONTEND_URL is rewritten only
# while it still points at that address: an operator who set it to a domain
# keeps it. The Caddyfile is Trinity's alone (operators' sites live in
# Caddyfile.d), and an edited one is refused rather than overwritten. The
# domain step (PROV-015) is served by its on-demand `https://` site, which does
# not name the IP, and PRIVATE_NETWORK_CIDRS is re-read from .env on every render.
provision_apply_ip() {
    local ip="$1" provenance="$2" old="${3:-}" _tls
    # Before .env: a refused Caddyfile must leave the whole address change
    # unapplied, never FRONTEND_URL on the new IP with Caddy on the old one. The
    # address is not recorded, so the refresh says so again on its next tick.
    provision_caddyfile_writable || provision_die "the new address ${ip} was NOT applied (.env and Caddy are unchanged)."
    if [ -z "$old" ] || [ "$(env_value FRONTEND_URL)" = "https://${old}" ]; then
        set_env_key FRONTEND_URL "https://${ip}"
    else
        echo "→ .env: FRONTEND_URL is $(env_value FRONTEND_URL) (not the old IP) — left alone."
    fi
    chmod 0600 .env
    echo "→ .env: FRONTEND_URL=$(env_value FRONTEND_URL), TRINITY_INSTALL_SOURCE=${provenance}"

    provision_caddyfile "$ip" "$provenance" \
        || provision_die "could not write the Caddy configuration."

    # Verify the certificate was actually ISSUED. Without this the failure is
    # silent and worse than silent: Caddy serves a TLS error, this script exits
    # 0, and the summary prints a confident https:// URL. Trinity is not up yet,
    # so Caddy answers 502 — which is the point: curl without -f treats an HTTP
    # error as success, so a zero exit means the handshake completed and the
    # chain validated against the system trust store. Nothing weaker separates a
    # real Let's Encrypt certificate from Caddy's internal-CA fallback.
    _tls=failed
    for _try in $(seq 1 30); do
        if curl -sS -o /dev/null --max-time 10 "https://${ip}/" 2>/dev/null; then
            _tls=ok
            break
        fi
        sleep 5
    done
    printf '%s\n' "$_tls" > /etc/trinity/tls-status
    if [ "$_tls" = "ok" ]; then
        echo "→ TLS: certificate issued for ${ip}."
    else
        # Never fatal: an instance serving over HTTP with an honest banner beats
        # one that refuses to finish booting.
        echo "⚠️  TLS: no valid certificate for ${ip} after ~150s. Trinity will still start." >&2
        echo "    Check: journalctl -u caddy -n 100" >&2
    fi
}

# Which admin path a `--cloud aws` install takes when nobody chose one (#3004).
# AWS Marketplace review requires the first admin to prove control of the
# instance with a value unique to it, and a doc-driven install on EC2 is the
# same exposure: its IP appears in certificate-transparency logs as soon as
# Caddy asks for a certificate. So an AWS install with no password takes the
# instance-ID claim instead of a generated password. A password (environment
# or .env) or an explicit ADMIN_PASSWORD_SOURCE is always left alone, and the
# other clouds are unchanged.
provision_default_admin_source() {
    [ "$PROVISION_CLOUD" = "aws" ] || return 0
    [ -z "${ADMIN_PASSWORD:-}" ] && [ -z "$(env_value ADMIN_PASSWORD)" ] || return 0
    [ -z "${ADMIN_PASSWORD_SOURCE:-}" ] && [ -z "$(env_value ADMIN_PASSWORD_SOURCE)" ] || return 0
    export ADMIN_PASSWORD_SOURCE=instance-id
    echo "→ Admin: none supplied — the first visitor proves this is their instance with its EC2 instance ID at /setup."
}

# The instance-ID claim file (#3004): `<data path>/setup-claim`, seen by the
# backend as /data/setup-claim. Written only when the caller exported
# ADMIN_PASSWORD_SOURCE=instance-id, so the refresh timer (which exports
# nothing) never writes it. Written once per instance: never over an existing
# file, and never once `.env` records the instance-id source — that marker means
# a previous run already went through here, and the backend deletes the file
# after the admin is created, so re-creating it would hand the credential back.
provision_setup_claim() {
    [ "${ADMIN_PASSWORD_SOURCE:-}" = "instance-id" ] || return 0
    [ "$(env_value ADMIN_PASSWORD_SOURCE)" = "instance-id" ] && return 0
    [ "$PROVISION_CLOUD" = "aws" ] \
        || provision_die "ADMIN_PASSWORD_SOURCE=instance-id needs an EC2 instance ID; --cloud ${PROVISION_CLOUD} has none."
    local data_path id
    data_path="${TRINITY_DATA_PATH:-}"
    [ -n "$data_path" ] || data_path="$(env_value TRINITY_DATA_PATH)"
    [ -n "$data_path" ] || data_path="./trinity-data"
    [ -e "${data_path}/setup-claim" ] && return 0
    id="$(provision_aws_imds meta-data/instance-id || true)"
    # Fail closed: an instance-id install with no claim has no way in.
    case "$id" in
        i-[0-9a-f]*) ;;
        *) provision_die "could not read this instance's ID from the EC2 metadata service." ;;
    esac
    mkdir -p "$data_path"
    # The data dir belongs to uid 1000, so anything running as that user could
    # plant a symlink at the temp path. Remove whatever is there, then create
    # the file exclusively (noclobber opens with O_EXCL, so a link planted in
    # between makes this fail instead of being followed), and chown with -h.
    # umask 077 makes it 0600 at creation; no chmod, which would follow a link.
    local tmp="${data_path}/setup-claim.tmp"
    rm -f "$tmp"
    ( set -C; umask 077; printf '%s\n' "$id" > "$tmp" ) \
        || provision_die "could not create ${tmp}."
    chown -h 1000:1000 "$tmp"
    mv -f "$tmp" "${data_path}/setup-claim"
    # Recorded with the claim, so a run that exports nothing (the refresh timer
    # finishing a pending site phase) still installs on the claim path, and so
    # the marker check above knows this instance's claim was already written.
    set_env_key ADMIN_PASSWORD_SOURCE instance-id
    echo "→ Setup claim: the instance ID is required at /setup."
}

# Follow a changed public address (#3004). EC2 releases the public IPv4 on stop
# and assigns a new one on start, and an Elastic IP can attach after first boot
# has already read the temporary one.
#
# Two halves, because the check runs under `||` (which switches set -e off for
# everything it calls) and the writes must not. provision_refresh_target prints
# the new address and succeeds only when there is one to apply; it is silent
# otherwise, since the timer runs it every five minutes. An empty metadata read
# keeps the current address: a hiccup must not blank a working configuration.
provision_refresh_target() {
    local old new
    old="$(cat /etc/trinity/public-ip 2>/dev/null || true)"
    new="$(provision_metadata_ip || true)"
    [ -n "$new" ] && [ "$new" != "$old" ] || return 1
    printf '%s' "$new"
}

# Apply a new address and recreate the backend, the one service that reads
# FRONTEND_URL, with the images it already has: no pull, no build, no other
# service. A stop/start must never upgrade Trinity. The address is recorded
# last, so any failure above leaves the old one and the next tick retries.
provision_refresh_apply() {
    local old="$1" new="$2" provenance
    echo "→ Public IP changed: ${old:-none} → ${new}"
    provenance="$(env_value TRINITY_INSTALL_SOURCE)"
    provision_apply_ip "$new" "${provenance:-$(provision_default_provenance)}" "$old"
    docker compose "${COMPOSE_FILES[@]}" up -d --no-deps --no-build --pull never backend \
        || provision_die "could not recreate the backend with the new FRONTEND_URL."
    echo "$new" > /etc/trinity/public-ip
    echo "→ Now serving on https://${new}"
}

# The timer that runs the refresh. Written on every cloud: it is one
# metadata read every five minutes and does nothing while the address holds.
# It repeats this install's own mode (--hosted or not), which decides the
# compose files the backend is recreated from.
provision_refresh_units() {
    local _hosted=""
    [ "$HOSTED" = "1" ] && _hosted=" --hosted"
    cat > /etc/systemd/system/trinity-ip-refresh.service <<UNIT
[Unit]
Description=Trinity: follow a changed public IP (Caddyfile, certificate, FRONTEND_URL)
After=network-online.target docker.service trinity-docker-firewall.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart="${PWD}/scripts/deploy/start.sh" --provision --cloud ${PROVISION_CLOUD} --refresh-ip${_hosted} --unattended
# The script prints only on a change or a failure; logging its output at
# notice and dropping everything below keeps systemd's own Starting/Finished
# lines, every five minutes, out of the journal.
SyslogLevel=notice
LogLevelMax=notice
UNIT
    cat > /etc/systemd/system/trinity-ip-refresh.timer <<UNIT
[Unit]
Description=Trinity: check the public IP after boot and every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT
    systemctl daemon-reload
    # Started now, not only enabled: the Elastic IP case changes the address
    # during THIS boot. Never fatal: the address rarely changes, and the site
    # itself is already configured.
    systemctl enable --now trinity-ip-refresh.timer \
        || echo "⚠️  trinity-ip-refresh.timer not enabled — a changed public IP will need: $0 --provision --cloud ${PROVISION_CLOUD} --refresh-ip" >&2
}

# One provisioning run at a time, shared by every writer of the host's web
# configuration: --provision (and its refresh timer) and, on a host Trinity
# provisioned, an ordinary `start.sh --hosted` upgrade (trinity-enterprise#873).
# Held until this script exits. Idempotent within one run. With `nonblocking`
# it fails instead of waiting — the refresh timer never queues behind a run.
_PROVISION_LOCK_HELD=0
provision_lock() {
    [ "$_PROVISION_LOCK_HELD" = "1" ] && return 0
    exec 9>/run/trinity-provision.lock
    if [ "${1:-}" = "nonblocking" ]; then
        flock -n 9 || return 1
    elif ! flock -n 9; then
        echo "Waiting for another provisioning run to finish (/run/trinity-provision.lock)..."
        flock 9
    fi
    _PROVISION_LOCK_HELD=1
}

# Is this a host whose Caddy Trinity provisioned? The site phase records the
# public address and the machine phase installs the caddy unit; both together,
# and nothing that needs the metadata service or a re-run of --provision.
provision_managed_caddy() {
    [ "$(id -u)" = "0" ] || return 1
    [ -s /etc/trinity/public-ip ] || return 1
    command -v systemctl >/dev/null 2>&1 && systemctl cat caddy.service >/dev/null 2>&1
}

if [ "$PROVISION" = "1" ]; then
    [ "$(uname -s)" = "Linux" ] || provision_die "only runs on Linux — it installs system packages, resets the firewall and claims :80/:443."
    [ "$(id -u)" = "0" ] || provision_die "must run as root."
    case "$PROVISION_CLOUD" in
        digitalocean|vultr|aws) ;;
        "") provision_die "--cloud is required (supported: digitalocean, vultr, aws)." ;;
        *)  provision_die "unsupported --cloud '${PROVISION_CLOUD}' (supported: digitalocean, vultr, aws)." ;;
    esac
    # The metadata service is the "this is a fresh cloud VM, not somebody's
    # laptop" guard, and it costs one request: nothing on a laptop answers on
    # 169.254.169.254.
    provision_on_cloud \
        || provision_die "no ${PROVISION_CLOUD} metadata service reachable — refusing to provision a machine that is not a ${PROVISION_CLOUD} instance."

    # One provisioning run at a time: the refresh timer (provision_refresh_units)
    # fires during first boot, and two runs would each restart Caddy and bring
    # the stack up. The lock is held until this script exits, install included.
    if [ "$PROVISION_PHASE" = "refresh" ]; then
        # Never queue behind another run: the next tick checks again.
        provision_lock nonblocking || exit 0
    else
        provision_lock
    fi

    if [ "$PROVISION_PHASE" = "refresh" ]; then
        [ -f .env ] || provision_die "no .env here — run this from the Trinity install directory."
        _new_ip="$(provision_refresh_target)" || exit 0
        if [ ! -e /etc/trinity/site-pending ]; then
            _old_ip="$(cat /etc/trinity/public-ip 2>/dev/null || true)"
            provision_refresh_apply "$_old_ip" "$_new_ip"
            exit 0
        fi
        # First boot stopped for want of an address and now there is one: run
        # the site phase and the install it never reached, as the provenance it
        # recorded. This is the one refresh that continues into the install.
        echo "→ Public IP ${_new_ip} is now assigned: finishing the setup first boot could not complete."
        PROVISION_PROVENANCE="$(env_value TRINITY_INSTALL_SOURCE)"
        PROVISION_PHASE=site
        rm -f /etc/trinity/firstboot-failed
    fi

    echo "Provisioning host (cloud: ${PROVISION_CLOUD}, phase: ${PROVISION_PHASE})..."
    if [ "$PROVISION_PHASE" = "caddy" ]; then
        # Re-render the web-server config only. Reads the instance's own IP and
        # provenance back from where the site phase recorded them, so applying a
        # PRIVATE_NETWORK_CIDRS change cannot re-stamp either.
        _caddy_ip="$(cat /etc/trinity/public-ip 2>/dev/null || provision_metadata_ip || true)"
        [ -n "$_caddy_ip" ] || provision_die "could not determine this instance's public IP — has it been provisioned?"
        [ -f .env ] || provision_die "no .env here — run this from the Trinity install directory."
        provision_caddyfile "$_caddy_ip" "$(env_value TRINITY_INSTALL_SOURCE)" \
            || provision_die "could not write the Caddy configuration."
        [ "$CADDY_DRY_RUN" = "1" ] || echo "Caddy configuration applied (restarted or reloaded only if it changed)."
        exit 0
    fi
    [ "$PROVISION_PHASE" = "site" ]    || provision_machine
    [ "$PROVISION_PHASE" = "machine" ] || provision_site
    echo ""
    if [ "$PROVISION_PHASE" = "machine" ]; then
        echo "Host provisioned (machine phase) — Trinity itself is NOT installed by this phase."
        exit 0
    fi
fi
# -----------------------------------------------------------------------------

# --- Upgrading a host Trinity provisioned (trinity-enterprise#873) ------------
# A re-run of `start.sh --hosted` is the documented upgrade, and on a host whose
# Caddy Trinity provisioned it now also re-renders Caddy once the new stack is
# healthy (see the end of this script). From here to exit it holds the same lock
# the IP-refresh timer takes, so a refresh cannot rewrite the Caddyfile or
# recreate a service in the middle of the upgrade. The ordinary web listener
# moves to loopback first, as a fresh provision would publish it: only Caddy,
# on this host, needs it. A non-empty FRONTEND_BIND_ADDRESS (shell or .env) is
# the operator's choice and is kept.
MANAGED_CADDY=0
if [ "$HOSTED" = "1" ] && provision_managed_caddy; then
    MANAGED_CADDY=1
    provision_lock
    if [ -z "${FRONTEND_BIND_ADDRESS:-}" ] && [ -z "$(env_value FRONTEND_BIND_ADDRESS)" ]; then
        set_env_key FRONTEND_BIND_ADDRESS 127.0.0.1
        echo "→ .env: FRONTEND_BIND_ADDRESS=127.0.0.1 (the web listener is reached only through Caddy)."
    fi
fi
# -----------------------------------------------------------------------------

# Fail fast with ONE consolidated, actionable message rather than crashing
# mid-run. Docker daemon + Compose v2 are hard requirements. `docker info` also
# doubles as the "daemon actually reachable" check the DOCKER_GID probe and
# `compose up` below both assume.
_preflight_problems=()
if ! docker info >/dev/null 2>&1; then
    _preflight_problems+=("Docker daemon not reachable — start Docker Desktop (macOS) or 'sudo systemctl start docker' (Linux), then re-run.")
fi
if ! docker compose version >/dev/null 2>&1; then
    _preflight_problems+=("Docker Compose v2 missing — upgrade Docker so the 'docker compose' plugin is present ('docker-compose' v1 is not supported).")
fi
if [ ${#_preflight_problems[@]} -gt 0 ]; then
    echo "❌ Pre-flight checks failed:" >&2
    for _p in "${_preflight_problems[@]}"; do echo "   • ${_p}" >&2; done
    echo "" >&2
    exit 1
fi

# Port conflicts are a WARNING, not a hard stop: on a re-run Trinity itself
# holds these ports (idempotent bring-up), so failing would break the common
# "start.sh again" case. `bash /dev/tcp` is portable (no lsof/ss/nc dependency);
# the redirect is guarded so `set -e` never trips on a free port.
_port_busy() { (exec 3<>"/dev/tcp/127.0.0.1/$1") >/dev/null 2>&1 && exec 3>&- 3<&- ; }
_busy_ports=()
# #2280: probe the port the Web UI will ACTUALLY bind. Both prod and hosted
# publish `${FRONTEND_PORT:-80}`, so hardcoding 80 warned about a port Trinity
# no longer uses and stayed silent about the one it does — while this message's
# own advice is "set FRONTEND_PORT". On a first install there is no .env to
# read yet, so the default is 80, which is what will be bound.
_preflight_frontend_port="${FRONTEND_PORT:-$(env_value FRONTEND_PORT)}"
_preflight_frontend_port="${_preflight_frontend_port:-80}"
_preflight_ports=("$_preflight_frontend_port" 8000 8080 6379)
# trinity-enterprise#873: hosted also publishes the PROXY-protocol listener on
# 127.0.0.1:${CADDY_PROXY_PORT:-18082}.
if [ "$HOSTED" = "1" ]; then
    _preflight_caddy_port="$(provision_proxy_port)"
    _preflight_ports+=("${_preflight_caddy_port:-18082}")
fi
for _pp in "${_preflight_ports[@]}"; do _port_busy "$_pp" && _busy_ports+=("$_pp"); done
if [ ${#_busy_ports[@]} -gt 0 ]; then
    echo "ℹ️  Ports already in use: ${_busy_ports[*]}."
    echo "    If this is a re-run, that's expected — they're Trinity's own containers."
    echo "    If it's a fresh install and something else owns them, stop that service"
    echo "    (or set FRONTEND_PORT= in .env for the Web UI) before continuing."
    echo ""
fi
# -----------------------------------------------------------------------------

if [ ! -f .env ]; then
    echo "⚠️  No .env file found. Creating from template..."
    cp .env.example .env
    echo "✅ Created .env file. Please update with your configuration."
    echo ""
fi

# Auto-generate openssl-hex-32 secrets if blank.
# CREDENTIAL_ENCRYPTION_KEY, SECRET_KEY, and INTERNAL_API_SECRET are all
# 32-byte hex strings with no rotation story today — operator either has
# one or doesn't, and a fresh install needs one. Generating them on first
# boot is friendlier than the prior "boot, fail with a cryptic JWT error,
# go read the docs" path. (#443)
ensure_hex32_secret() {
    local var="$1"
    if grep -qE "^${var}=.+" .env 2>/dev/null; then
        return 0
    fi
    local val
    val=$(openssl rand -hex 32)
    if grep -qE "^${var}=$" .env 2>/dev/null; then
        sed -i.bak "s/^${var}=$/${var}=${val}/" .env && rm -f .env.bak
    else
        echo "${var}=${val}" >> .env
    fi
    echo "Auto-generated ${var}"
}

ensure_hex32_secret CREDENTIAL_ENCRYPTION_KEY
ensure_hex32_secret SECRET_KEY
ensure_hex32_secret INTERNAL_API_SECRET
# AGENT_AUTH_SECRET (#1159): stable master from which the backend derives each
# agent's in-container auth token. Same persist-once, never-rotate contract as
# the three above — once set it must not change, or every agent's token would
# shift and the running fleet would 401 until recreated.
ensure_hex32_secret AGENT_AUTH_SECRET

# An operator-supplied ADMIN_PASSWORD in the ENVIRONMENT is written through to
# `.env` (#2380). The deploy docs ask the reader to put their own password at
# the top of a one-screen install script; without this, every such script has to
# hand-roll its own `.env` writer — which is exactly the duplication --provision
# exists to remove. `.env` wins if it already has one: this never overwrites a
# password an install has already committed to. "Has one" is decided by
# `env_value`, i.e. the way compose reads it: `ADMIN_PASSWORD=""`, `=''` and a
# trailing space are all blank, not set (a raw `=.+` grep called them set).
if [ -n "${ADMIN_PASSWORD:-}" ] && [ -z "$(env_value ADMIN_PASSWORD)" ]; then
    set_env_key ADMIN_PASSWORD "$ADMIN_PASSWORD"
    echo "Wrote ADMIN_PASSWORD from the environment to .env."
fi

# ADMIN_PASSWORD has no sensible default. Interactively we fail fast rather than
# boot into a state the operator can't log into (#443). Unattended (#39), we
# generate a strong one and surface it in the final summary so an agent-run
# install never hard-stops on a TTY.
#
# One deliberate exception (ent#580): ADMIN_PASSWORD_SOURCE=browser, which a
# marketplace first boot and the DigitalOcean script install (#3799) set. There the blank IS the point — no admin is
# provisioned, and the first person to open the instance creates it at /setup,
# no terminal involved. The marker is persisted to `.env` because this script is
# also the documented UPDATE path (`start.sh --hosted`, often --unattended): a
# later run that had forgotten why the password is blank would generate one, and
# the backend re-syncs `.env`'s password over the one the operator chose in the
# browser on the very next boot. A real ADMIN_PASSWORD in `.env` still wins over
# the marker, which is also the recovery path for a forgotten browser password.
GENERATED_ADMIN_PASSWORD=""
ADMIN_IN_BROWSER=0
ensure_admin_password() {
    # Blank vs set is compose's reading (`env_value`), not a raw grep: `=""`,
    # `=''` and `= ` render EMPTY in the hosted compose, so they are blank here.
    local current
    current="$(env_value ADMIN_PASSWORD)"
    if [ -n "$current" ]; then
        # The documented minimum is 12 characters. The /setup form and the
        # in-app password change enforce it, but the backend only warns about
        # a shorter ADMIN_PASSWORD and provisions the admin with it anyway, so
        # this is the one place the .env path can refuse it. The length is
        # reported, never the value.
        [ "${#current}" -ge 12 ] && return 0
        cat >&2 <<EOF

ERROR: ADMIN_PASSWORD in .env is ${#current} characters; the minimum is 12.
       Set a longer one in .env, then re-run start.sh. The backend applies a
       changed ADMIN_PASSWORD to the admin account on its next start, so the
       new value becomes the admin login (Settings → General → Password
       changes it later).

EOF
        exit 1
    fi
    local src="${ADMIN_PASSWORD_SOURCE:-$(env_value ADMIN_PASSWORD_SOURCE)}"
    # `instance-id` (#3004, PROV-018) is the AWS variant: the same blank
    # password, with /setup also asking for the EC2 instance ID.
    if [ "$src" = "browser" ] || [ "$src" = "instance-id" ]; then
        # Explicitly blank, not absent: the hosted compose file renders an empty
        # ADMIN_PASSWORD (`${ADMIN_PASSWORD?}`) but still refuses an unset one.
        # Any `ADMIN_PASSWORD=` line already reads blank (checked above).
        grep -qE '^ADMIN_PASSWORD=' .env 2>/dev/null || set_env_key ADMIN_PASSWORD ""
        [ "$(env_value ADMIN_PASSWORD_SOURCE)" = "$src" ] || set_env_key ADMIN_PASSWORD_SOURCE "$src"
        ADMIN_IN_BROWSER=1
        echo "ADMIN_PASSWORD left blank (ADMIN_PASSWORD_SOURCE=${src}): the first visitor creates the admin at /setup."
    elif [ "$UNATTENDED" = "1" ]; then
        GENERATED_ADMIN_PASSWORD=$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | head -c 24)
        set_env_key ADMIN_PASSWORD "$GENERATED_ADMIN_PASSWORD"
        echo "Auto-generated ADMIN_PASSWORD (unattended) — shown in the summary below."
    else
        cat >&2 <<EOF

ERROR: ADMIN_PASSWORD is blank in .env.
       Choose a strong password (12+ chars; the backend will reject
       weak defaults like "password" or "admin"), then re-run start.sh.
       For an unattended/agent-run install, pass --unattended (or set
       TRINITY_UNATTENDED=1) and one will be generated and printed for you.

EOF
        exit 1
    fi
}
ensure_admin_password

# A model API key isn't required to BOOT (the stack starts fine), but agents
# can't run without one. Warn now and surface it in the summary rather than let
# the user discover it only when their first agent fails. (#39)
MODEL_KEY_MISSING=0
if ! grep -qE '^(ANTHROPIC_API_KEY|GOOGLE_API_KEY|CLAUDE_CODE_OAUTH_TOKEN)=.+' .env 2>/dev/null; then
    MODEL_KEY_MISSING=1
fi

# Issue #589 — Redis passwords are mandatory.
# On fresh installs (no redis-data volume), generate them automatically.
# On existing deployments with data, refuse and point at the migration doc:
# re-keying a populated Redis would lock the backend out of its own data.
volume_exists() {
    docker volume inspect "$(compose_project_name)_redis-data" >/dev/null 2>&1 \
        || docker volume inspect redis-data >/dev/null 2>&1
}

ensure_redis_passwords() {
    local missing=()
    grep -qE '^REDIS_PASSWORD=.+'         .env 2>/dev/null || missing+=(REDIS_PASSWORD)
    grep -qE '^REDIS_BACKEND_PASSWORD=.+' .env 2>/dev/null || missing+=(REDIS_BACKEND_PASSWORD)
    if [ ${#missing[@]} -eq 0 ]; then
        return 0
    fi

    if volume_exists; then
        cat >&2 <<EOF

ERROR: Redis volume already exists but ${missing[*]} is/are missing from .env.
       Re-keying a populated Redis will lock the backend out of its own data.
       See docs/migrations/REDIS_AUTH.md for the upgrade path.

EOF
        return 1
    fi

    echo "Generating Redis passwords (fresh install)..."
    for var in "${missing[@]}"; do
        if grep -qE "^${var}=$" .env 2>/dev/null; then
            sed -i.bak "s/^${var}=$/${var}=$(openssl rand -hex 24)/" .env && rm -f .env.bak
        else
            echo "${var}=$(openssl rand -hex 24)" >> .env
        fi
    done
    echo "Auto-generated ${missing[*]}"
}

ensure_redis_passwords

# Issue #874: backend + scheduler run as UID 1000 (non-root). Ensure the host
# path bind-mounted at /data exists with the right owner BEFORE compose up,
# otherwise Docker creates it root-owned and UID 1000 cannot write trinity.db.
# Idempotent — re-running on a correctly-owned dir is a no-op. macOS Docker
# Desktop translates UIDs through osxfs / virtiofs so the chown is mostly
# cosmetic there; on Linux it is load-bearing.
ensure_data_path_ownership() {
    # Mirror the default used by docker-compose.prod.yml: ${TRINITY_DATA_PATH:-./trinity-data}.
    # Dev compose uses a named volume and is unaffected.
    local data_path
    data_path="${TRINITY_DATA_PATH:-}"
    [ -z "$data_path" ] && data_path=$(env_value TRINITY_DATA_PATH)
    [ -z "$data_path" ] && data_path="./trinity-data"

    mkdir -p "$data_path"
    # Only chown on Linux. macOS would `chown 1000:1000` to a user that
    # doesn't exist (no fail, but pointless), and Docker Desktop ignores it.
    if [ "$(uname -s)" = "Linux" ]; then
        if [ "$(stat -c '%u' "$data_path" 2>/dev/null)" != "1000" ]; then
            if ! chown -R 1000:1000 "$data_path" 2>/dev/null; then
                sudo chown -R 1000:1000 "$data_path" || {
                    echo "ERROR: failed to chown $data_path to 1000:1000."
                    echo "       Backend will fail to create /data/trinity.db. Run manually:"
                    echo "         sudo chown -R 1000:1000 \"$data_path\""
                    exit 1
                }
            fi
        fi
    fi
}

ensure_data_path_ownership

# Issue #874 / #1131: backend runs as UID 1000 (non-root) but still needs to
# talk to /var/run/docker.sock, so compose joins it to the socket's group via
# `group_add: ["${DOCKER_GID:-999}"]`. The GID it must join is the group that
# owns the socket *as a container sees it*, which varies by runtime: a Linux
# bind mount exposes the host `docker` group (Debian/Ubuntu 999, RHEL/Fedora
# ~991, Arch 990); Docker Desktop / Colima / Rancher present it root-group-owned
# (GID 0). The old code wrongly assumed Docker Desktop *ignores* group_add and
# returned early on non-Linux, leaving the default 999 — Docker Desktop does
# NOT ignore it, so the backend was denied socket access and the Agents page
# silently showed "No agents" (#1131).
#
# So detect the value that is correct everywhere by probing the GID a throwaway
# container sees on the very socket compose mounts. The probe is the PRIMARY
# path on every runtime: a host-side `getent group docker` only sees the host
# docker group and silently mis-detects whenever the in-container socket GID
# differs from it — not just non-Linux, but Linux Docker Desktop / rootless /
# Colima too (all present the socket root-group-owned, GID 0, while a `docker`
# group may still exist on the host at some other GID). On a native Linux daemon
# the bind mount preserves the host docker-group GID, so the probe returns the
# same value `getent` would; `getent` survives only as the offline Linux
# fallback for when the probe can't run (daemon down, alpine unpullable, or
# SELinux denies the socket bind). An explicit DOCKER_GID=<n> in .env always
# wins (no probe). Note: by the time this runs the daemon must be up anyway —
# the base-image check and `compose up` below both require it — so the probe's
# daemon dependency costs nothing the rest of start.sh doesn't already need.
_probe_docker_gid() {
    # GID of /var/run/docker.sock as a container sees it — the value the backend
    # must join. Uses the same host socket path compose mounts, so it introduces
    # no new assumption. `stat -c` is supported by both alpine and busybox; tr
    # strips the trailing newline and any non-digit noise. The pipe makes the
    # function exit 0 even when the daemon is down, so `set -e` never trips here.
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
        alpine stat -c '%g' /var/run/docker.sock 2>/dev/null | tr -dc '0-9'
}
ensure_docker_gid() {
    # Respect an explicit override — any DOCKER_GID=<digits>, including 0.
    grep -qE '^DOCKER_GID=[0-9]+' .env 2>/dev/null && return 0
    # Probe FIRST — it reads the GID the backend container will actually see on
    # the socket compose mounts, so it is correct on every runtime (Docker
    # Desktop / Colima / rootless → 0; native Linux daemon → host docker GID).
    local detected
    detected=$(_probe_docker_gid)
    # Offline Linux fallback only when the probe couldn't run (daemon down,
    # alpine unpullable, SELinux denied the bind): on a Linux bind mount the
    # host docker-group GID is the best available guess. Non-Linux has no
    # offline fallback — warn below.
    if [ -z "$detected" ] && [ "$(uname -s)" = "Linux" ]; then
        detected=$(getent group docker 2>/dev/null | cut -d: -f3)
    fi
    if [ -z "$detected" ]; then
        echo "WARNING: could not determine docker.sock group GID (daemon down or probe"
        echo "         image unavailable). Set DOCKER_GID=<gid> in .env (Docker Desktop: 0)"
        echo "         and re-run. Compose falls back to 999 (Debian/Ubuntu default)."
        return 0
    fi
    if grep -qE '^DOCKER_GID=$' .env 2>/dev/null; then
        sed -i.bak "s/^DOCKER_GID=$/DOCKER_GID=${detected}/" .env && rm -f .env.bak
    else
        echo "DOCKER_GID=${detected}" >> .env
    fi
    echo "Set DOCKER_GID=${detected} (docker.sock in-container group)"
}

ensure_docker_gid

# --- Resolve the hosted image tag (#2280) ------------------------------------
# Precedence: an explicit shell/CI value > `.env` > `latest`. Reading `.env` is
# the whole point: it is where every other knob in this install lives and the
# only place an --unattended or marketplace install can persist a pin. Exporting
# an unconditional default instead — as this first shipped — silently beat the
# operator's own `.env` line, because compose gives the shell environment
# precedence over `.env`. The summary then printed `Currently pinned to: latest`
# as though they had chosen it, which is exactly the unscheduled upgrade the
# rest of this script warns about.
#
# Parsed by the shared env_value() helper, which mirrors compose's own dotenv
# rules — quotes stripped, inline ` # comment` stripped, last-wins on a repeated
# key. The hand-rolled parse this replaces kept the quotes and swallowed the
# comment into the value, and because the result is exported it beat compose's
# correct parse for every service image ref too.
resolve_image_tag() {
    if [ -z "${TRINITY_IMAGE_TAG:-}" ]; then
        TRINITY_IMAGE_TAG=$(env_value TRINITY_IMAGE_TAG)
    fi
    TRINITY_IMAGE_TAG="${TRINITY_IMAGE_TAG:-latest}"
    export TRINITY_IMAGE_TAG
}
resolve_image_tag

# --- Activate the Cloudflare Tunnel profile when a token is present (#2280) ---
# `cloudflared` is profile-gated (`profiles: ["tunnel"]`), so it starts only
# under `--profile tunnel`. docs/DEPLOYMENT.md presents the tunnel as the
# default posture for a public instance and says the service "is already in the
# compose file, set TUNNEL_TOKEN" — which was true and useless: setting the
# token and running this script produced no tunnel container, no error, and left
# the instance in the plain-HTTP-on-a-public-IPv4 state the same table says to
# avoid. A non-empty TUNNEL_TOKEN is unambiguous intent, so honour it.
#
# Hosted only: the dev stack is a localhost workflow and its file set is
# untouched by this change.
#
# The profile is also PERSISTED to `.env` as COMPOSE_PROFILES. Compose acts only
# on services in the active profile set, so without it every command this script
# prints in its own summary — `docker compose -f docker-compose.hosted.yml stop`,
# `logs -f` — silently excludes `trinity-cloudflared`: `stop` leaves the tunnel
# container running and the instance publicly reachable after the operator has
# been told the stack is down. Compose reads COMPOSE_PROFILES from `.env`
# (verified), so persisting it once makes every later bare command correct,
# including ones a human types weeks from now. Additive: an operator who already
# listed other profiles keeps them.
persist_compose_profile() {
    local want="$1" cur
    cur=$(env_value COMPOSE_PROFILES)
    case ",${cur}," in *",${want},"*) return 0 ;; esac
    # Append rather than rewrite in place. Compose resolves a duplicated `.env`
    # key last-wins (verified), so appending the merged list is sufficient — and
    # it keeps an operator-authored value out of a `sed` replacement, where an
    # `&` or a delimiter in the existing value would be substitution syntax
    # rather than text. Re-running is a no-op: the second pass finds the profile
    # already listed and returns above.
    echo "COMPOSE_PROFILES=${cur:+${cur},}${want}" >> .env
    echo "Persisted COMPOSE_PROFILES=${cur:+${cur},}${want} to .env so 'docker compose ... stop|logs' also acts on the tunnel."
}

if [ "$HOSTED" = "1" ]; then
    _tunnel_token="${TUNNEL_TOKEN:-$(env_value TUNNEL_TOKEN)}"
    if [ -n "$_tunnel_token" ]; then
        COMPOSE_FILES+=(--profile tunnel)
        echo "TUNNEL_TOKEN set → starting the Cloudflare Tunnel (profile 'tunnel')."
        persist_compose_profile tunnel
    fi
fi

# --- Refuse a silent data switch, in EITHER direction (#2280) -----------------
# Dev and hosted share a compose project name but NOT a /data source:
# docker-compose.yml mounts the named volume `trinity-data`, while hosted
# (inheriting prod) binds ${TRINITY_DATA_PATH:-./trinity-data}. So crossing
# between them comes up against an EMPTY database and migrates from zero while
# the real one sits untouched — and Redis (`redis-data`, a named volume both
# files share) is NOT reset, so the result is a half-migrated install with live
# session/lock state pointing at rows that no longer exist.
#
# Nothing about "the same script, only the image source differs" prepares an
# operator for that, so refuse rather than warn: the failure is silent, and by
# the time it is noticed the fresh DB may have been written to.
#
# BOTH crossings are guarded. Only dev->hosted was, and hosted->dev is the
# likelier of the two — it needs no new flag, just a forgotten one — so the
# unguarded direction was the one an operator reaches by doing nothing special.
# The state is read ONCE into `_dev_volume` / `_hosted_db` and the two refusals
# branch off it, so the pair cannot drift into disagreeing about what it found.
_data_path="${TRINITY_DATA_PATH:-$(env_value TRINITY_DATA_PATH)}"
_data_path="${_data_path:-./trinity-data}"
# Absolute form for the printed `docker run -v` — `"$(pwd)/${_data_path#./}"`
# strips only a leading './', so TRINITY_DATA_PATH=/srv/trinity-data produced
# `/path/to/repo//srv/trinity-data` and would have copied the database into a
# directory nothing reads. (The value is no longer run through
# `tr -d '[:space:]'` either, so a path containing spaces survives the read.)
case "$_data_path" in
    /*) _data_abs="$_data_path" ;;
    *)  _data_abs="$(pwd)/${_data_path#./}" ;;
esac
_project=$(compose_project_name)
_dev_volume=0
docker volume inspect "${_project}_trinity-data" >/dev/null 2>&1 && _dev_volume=1
_hosted_db=0
[ -f "${_data_path}/trinity.db" ] && _hosted_db=1

# #4175: the dev `trinity-data` volume always exists, and stays empty on PostgreSQL.
dev_volume_has_db() {
    local volume
    volume="$(compose_project_name)_trinity-data"
    docker volume inspect "$volume" >/dev/null 2>&1 || return 1
    docker run --rm -v "${volume}:/v:ro" alpine test -s /v/trinity.db >/dev/null 2>&1
}

# db.sqlite_to_postgres leaves the marker beside the file it copied.
dev_volume_needs_copy() {
    local volume
    volume="$(compose_project_name)_trinity-data"
    docker volume inspect "$volume" >/dev/null 2>&1 || return 1
    docker run --rm -v "${volume}:/v:ro" alpine \
        sh -c 'test -s /v/trinity.db && test ! -e /v/trinity.db.copied-to-postgres' >/dev/null 2>&1
}

if [ "$HOSTED" = "1" ] && [ "$_hosted_db" = "0" ] && [ "$_dev_volume" = "1" ] && dev_volume_has_db; then
    echo "❌ Refusing to start: this checkout has a dev-stack database that --hosted cannot see." >&2
    echo "" >&2
    echo "   Found: docker volume '${_project}_trinity-data' (written by docker-compose.yml)" >&2
    echo "   Wanted: ${_data_abs}/trinity.db (the bind mount docker-compose.hosted.yml uses)" >&2
    echo "" >&2
    echo "   Starting anyway would migrate a NEW empty database from zero while the real" >&2
    echo "   one stays in the volume — and Redis is shared between the two stacks, so you" >&2
    echo "   would get a half-migrated install rather than a clean one." >&2
    echo "" >&2
    echo "   Copy the data across first (with the stack stopped):" >&2
    echo "       docker compose stop" >&2
    echo "       mkdir -p \"${_data_abs}\"" >&2
    echo "       docker run --rm -v ${_project}_trinity-data:/from -v \"${_data_abs}\":/to \\" >&2
    echo "           alpine sh -c 'cp -a /from/. /to/'" >&2
    echo "       ./scripts/deploy/start.sh --hosted" >&2
    echo "" >&2
    echo "   Or, to deliberately start fresh, set TRINITY_DATA_PATH to a new directory." >&2
    exit 1
fi

# The reverse switch, and the likelier mistake of the two: an operator who
# installed on the bind mount and later runs this script WITHOUT --hosted —
# having forgotten it, or followed an older doc — gets docker-compose.yml, an
# empty `trinity-data` named volume, and the same shared `redis-data`. That is
# the identical half-migrated state as above, with no warning at all, so it
# earns the same refusal rather than a one-directional one.
#
# #2528: the bind mount is what BOTH docker-compose.prod.yml and
# docker-compose.hosted.yml write, so this state is reached from a source-built
# production host just as readily as from a hosted one (the restart that filed
# the issue was a source-built production host). The message used to assert "installed with
# --hosted" and offer only `--hosted` as the remedy — which on a prod box would
# have pulled GHCR images onto a host that builds its own. It now names both
# installs and prints the invocation each one actually uses.
if [ "$HOSTED" != "1" ] && [ "$_hosted_db" = "1" ] && [ "$_dev_volume" = "0" ]; then
    echo "❌ Refusing to start: this checkout has a bind-mounted database that the dev stack cannot see." >&2
    echo "" >&2
    echo "   Found: ${_data_abs}/trinity.db (the TRINITY_DATA_PATH bind mount that" >&2
    echo "          docker-compose.prod.yml and docker-compose.hosted.yml use)" >&2
    echo "   Wanted: docker volume '${_project}_trinity-data' (what docker-compose.yml mounts)" >&2
    echo "" >&2
    echo "   Starting anyway would migrate a NEW empty database from zero while the real" >&2
    echo "   one stays in ${_data_abs} — and Redis is shared between the two stacks, so you" >&2
    echo "   would get a half-migrated install rather than a clean one." >&2
    echo "" >&2
    echo "   This is a production or hosted install. To UPDATE it, use the update command —" >&2
    echo "   it detects which file set this host runs (enterprise overlay included) (#3007):" >&2
    echo "       ./scripts/deploy/update.sh            # or: ./scripts/deploy/update.sh --check" >&2
    echo "   To just bring it up, use the file set it was installed with:" >&2
    echo "       docker compose -f docker-compose.prod.yml up -d    # source-built production" >&2
    echo "       docker compose -f docker-compose.prod.yml -f docker-compose.prod.enterprise.yml up -d" >&2
    echo "                                                          # ... with the enterprise submodule" >&2
    echo "       ./scripts/deploy/start.sh --hosted                  # prebuilt GHCR images" >&2
    echo "   (docker-compose.prod.yml is a complete standalone file — never stack it on" >&2
    echo "    docker-compose.yml with two -f flags; the merge does not validate.)" >&2
    echo "" >&2
    echo "   To move BACK to the dev stack, copy the data into the dev volume first" >&2
    echo "   (with the stack stopped):" >&2
    echo "       docker compose -f docker-compose.prod.yml stop      # or docker-compose.hosted.yml" >&2
    echo "       docker volume create ${_project}_trinity-data" >&2
    echo "       docker run --rm -v \"${_data_abs}\":/from -v ${_project}_trinity-data:/to \\" >&2
    echo "           alpine sh -c 'cp -a /from/. /to/'" >&2
    echo "       ./scripts/deploy/start.sh" >&2
    echo "" >&2
    echo "   Or, to deliberately start fresh, move ${_data_abs} aside." >&2
    exit 1
fi

# Both stores present (#2528). This is the state a wrong-file start LEAVES
# BEHIND: the real database in the bind mount and a freshly migrated (and, via
# the ent#124 first-run seed, freshly populated) one in the named volume.
# Neither refusal above fires — each is written for a clean crossing — so a
# repeat of the very mistake that created this state was silent. It cannot be
# a refusal: the copy-across remedy both refusals print leaves both stores in
# place, so refusing here would block the operator who did exactly what they
# were told. It can, and must, say which store the stack is about to use.
if [ "$_hosted_db" = "1" ] && [ "$_dev_volume" = "1" ]; then
    if [ "$HOSTED" = "1" ]; then
        _db_in_use="${_data_abs}/trinity.db (the bind mount docker-compose.hosted.yml uses)"
        _db_ignored="docker volume '${_project}_trinity-data' (what docker-compose.yml mounts)"
    else
        _db_in_use="docker volume '${_project}_trinity-data' (what docker-compose.yml mounts)"
        _db_ignored="${_data_abs}/trinity.db (the bind mount docker-compose.prod.yml / docker-compose.hosted.yml use)"
    fi
    echo "⚠️  Two databases found for this checkout — the stack will use ${_db_in_use}."
    echo "    Ignored: ${_db_ignored}."
    echo "    If the ignored one holds your real data, stop now (Ctrl-C) and bring the"
    echo "    stack up with the file set that mounts it; once you are sure which store"
    echo "    is live, remove the other so this warning stops."
    echo ""
fi

# Check base image before starting — without it, agent creation will silently fail.
#
# #2280: the backend creates agent containers from the literal local tag
# `trinity-agent-base:latest` (hardcoded in services/agent_service/lifecycle.py,
# allowlisted as `trinity-agent-base:*` by SEC-172), and compose cannot retag —
# so hosted mode PULLS the GHCR copy and tags it locally rather than spending
# 5-10 minutes building it. Retagging keeps the SEC-172 allowlist and the
# #1809 image-drift check untouched: both read the container's own reference,
# which stays `trinity-agent-base:latest` either way.
if [ "$HOSTED" = "1" ]; then
    _base_remote="ghcr.io/abilityai/trinity-agent-base:${TRINITY_IMAGE_TAG}"
    echo "Pulling agent base image (${_base_remote})..."
    if ! docker pull "$_base_remote"; then
        echo ""
        echo "ERROR: could not pull ${_base_remote}."
        echo "       Hosted mode cannot fall back to a local build — that is the"
        echo "       5-10 minute first boot it exists to avoid. Check network and"
        echo "       image-tag spelling (TRINITY_IMAGE_TAG=${TRINITY_IMAGE_TAG}), or"
        echo "       drop --hosted to build from source instead."
        exit 1
    fi
    docker tag "$_base_remote" trinity-agent-base:latest
    echo "Tagged locally as trinity-agent-base:latest (the reference the backend creates agents from)."
    echo ""
elif ! docker images --format "{{.Repository}}:{{.Tag}}" | grep -q "trinity-agent-base:latest"; then
    echo "⚠️  trinity-agent-base:latest not found."
    echo "   Building base agent image first (required for agent creation)..."
    echo ""
    ./scripts/deploy/build-base-image.sh
    echo ""
fi

# Build-time provenance (#926). Export git commit/branch/build-date so
# docker-compose's `backend.build.args` block forwards them as Dockerfile
# ARGs → ENV vars → `GET /api/version` payload. Best-effort: if the host
# isn't a git checkout (CI tarball install) fall back to "unknown" so the
# downstream Dockerfile defaults still produce a well-typed response.
# #2280: skipped in hosted mode. These feed `backend.build.args`, and
# docker-compose.hosted.yml has no build block — the provenance a pulled image
# reports was stamped by the publish workflow at release time, and re-exporting
# the local checkout's git state here would be, at best, inert and, at worst, a
# claim about a build this host did not do.
if [ "$HOSTED" != "1" ] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    export GIT_COMMIT=$(git rev-parse HEAD)
    export GIT_COMMIT_SUBJECT=$(git log -1 --pretty=%s)
    export GIT_COMMIT_TIMESTAMP=$(git log -1 --pretty=%cI)
    export GIT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
    # #993: dynamic version = curated semver (VERSION file) + git short sha
    # (+ ".dirty" when the tree has uncommitted changes), e.g.
    # "0.9.0+g4c640b6e". Env-stamped so dev and prod agree per commit.
    _base_ver=$(cat VERSION 2>/dev/null || echo unknown)
    _short_sha=$(git rev-parse --short=8 HEAD)
    git diff --quiet HEAD 2>/dev/null || _short_sha="${_short_sha}.dirty"
    export VERSION="${_base_ver}+g${_short_sha}"
fi
export BUILD_DATE=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# --- Docker Desktop Vector log-source fix (#1432) -----------------------------
# On Docker Desktop / VM-based Docker runtimes, Vector's default `docker_logs`
# source busy-loops and pegs the Docker VM at ~4 cores. Swap it for an on-disk
# file source via docker-compose.override.yml (auto-merged by `docker compose up`).
# Native Linux dockerd is unaffected. Opt out: TRINITY_LOCAL_LOG_SOURCE=docker.
# Force on: TRINITY_LOCAL_LOG_SOURCE=file. Default: auto-detect Docker Desktop.
# Hosted passes an explicit -f, which disables override AUTO-merge — but the
# override is still applicable, so it is appended to COMPOSE_FILES explicitly
# below rather than switched off. Forcing `_log_src=docker` under --hosted (as
# this first shipped) meant a hosted install on Docker Desktop or any VM-backed
# runtime shipped the very `docker_logs` source #1432 exists to avoid, and
# Vector busy-loops and pegs the Docker VM. The vector service is byte-identical
# between docker-compose.yml and the hosted file, so the override merges cleanly
# onto either.
_log_src="${TRINITY_LOCAL_LOG_SOURCE:-auto}"
if [ "$_log_src" = "auto" ]; then
    if docker info 2>/dev/null | grep -qi 'Docker Desktop'; then
        _log_src=file
    else
        _log_src=docker
    fi
fi
if [ "$_log_src" = "file" ]; then
    if [ ! -f docker-compose.override.yml ]; then
        cp docker-compose.override.example.yml docker-compose.override.yml
        echo "Docker Desktop detected → using the on-disk Vector log source (#1432)."
        echo "  Created docker-compose.override.yml. To opt out: delete it, or set"
        echo "  TRINITY_LOCAL_LOG_SOURCE=docker. Local logs land in /data/logs/local-*.json;"
        echo "  prefer 'docker compose logs -f <service>' to tail a single service."
    fi
    # Dev gets this by auto-merge; hosted must ask for it by name, because its
    # explicit -f turns auto-merge off. Order matters — the override has to come
    # after the base file it patches.
    if [ "$HOSTED" = "1" ]; then
        COMPOSE_FILES+=(-f docker-compose.override.yml)
    fi
fi
# -----------------------------------------------------------------------------

# --- Database: bundled PostgreSQL (#3159, #4175, HOST-022, HOST-023) ---------
# Every compose file runs PostgreSQL by default. An install whose store holds a
# SQLite database is refused before `compose pull`, because the compose default
# would otherwise point it at an empty server; the backend refuses that state
# too, for every path that does not run this script. POSTGRES_PASSWORD is written
# first, even on a refusal: the copy command needs the file to render. An existing
# non-empty DATABASE_URL is a decision already made and is never touched.
ensure_database() {
    local data_path url_set=0 url="" allow has_sqlite=0 password
    data_path="${TRINITY_DATA_PATH:-$(env_value TRINITY_DATA_PATH)}"
    data_path="${data_path:-./trinity-data}"

    if [ -z "$(env_value POSTGRES_PASSWORD)" ]; then
        # The postgres image applies the password only when it initialises an
        # empty volume, so a new one would lock the backend out of its data.
        if docker volume inspect "$(compose_project_name)_postgres-data" >/dev/null 2>&1; then
            if [ "$HOSTED" = "1" ]; then
                echo "ERROR: the PostgreSQL volume already exists but POSTGRES_PASSWORD is missing from .env." >&2
                echo "       Restore the original password to .env; a new one cannot open the existing data." >&2
                return 1
            fi
            # Dev compose used this default before #4175.
            set_env_key POSTGRES_PASSWORD trinity
            echo "Existing dev PostgreSQL volume: POSTGRES_PASSWORD set to its previous default in .env."
        else
            set_env_key POSTGRES_PASSWORD "$(openssl rand -hex 24)"
            echo "Auto-generated POSTGRES_PASSWORD"
        fi
    fi

    if [ -n "${DATABASE_URL+x}" ]; then
        url_set=1
        url="$DATABASE_URL"
    elif grep -qE '^[[:space:]]*(export[[:space:]]+)?DATABASE_URL=' .env 2>/dev/null; then
        url_set=1
        url="$(env_value DATABASE_URL)"
    fi
    [ -z "$url" ] || return 0

    allow="${TRINITY_ALLOW_SQLITE:-$(env_value TRINITY_ALLOW_SQLITE)}"
    if [ "$HOSTED" = "1" ]; then
        [ -s "${data_path}/trinity.db" ] && [ ! -e "${data_path}/trinity.db.copied-to-postgres" ] && has_sqlite=1
    else
        dev_volume_needs_copy && has_sqlite=1
    fi

    if [ "$url_set" = "1" ] && [ "$allow" = "1" ]; then
        echo "⚠️  This install runs on SQLite, which reached end-of-support on 2026-09-01 and"
        echo "    leaves Trinity in a later release. Move it: docs/migrations/SQLITE_TO_POSTGRES.md"
        return 0
    fi
    if [ "$url_set" = "1" ] || [ "$has_sqlite" = "1" ]; then
        echo "❌ Refusing to start: SQLite reached end-of-support on 2026-09-01." >&2
        if [ "$has_sqlite" = "1" ]; then
            echo "" >&2
            if [ "$url_set" = "1" ]; then
                echo "   This install has a SQLite database. Remove the DATABASE_URL= line from .env (an" >&2
                echo "   empty value selects SQLite), get this release's image, then copy it to PostgreSQL:" >&2
            else
                echo "   This install has a SQLite database. Get this release's image, then copy it to PostgreSQL:" >&2
            fi
            if [ "$HOSTED" = "1" ]; then
                echo "       docker compose ${COMPOSE_FILES[*]:-} pull backend" >&2
            else
                echo "       docker compose ${COMPOSE_FILES[*]:-} build backend frontend mcp-server scheduler" >&2
            fi
            echo "       docker compose ${COMPOSE_FILES[*]:-} run --rm backend python -m db.sqlite_to_postgres" >&2
            echo "   then re-run this script. Details: docs/migrations/SQLITE_TO_POSTGRES.md" >&2
            echo "" >&2
            echo "   To stay on SQLite for this release only, set both DATABASE_URL= (empty) and" >&2
            echo "   TRINITY_ALLOW_SQLITE=1 in .env." >&2
        else
            echo "   DATABASE_URL is empty in .env, which selects SQLite. Remove that line to use" >&2
            echo "   the bundled PostgreSQL, or set a postgresql:// URL." >&2
        fi
        return 1
    fi

    local user=trinity db=trinity
    if [ "$HOSTED" != "1" ]; then
        user="$(env_value POSTGRES_USER)"; user="${user:-trinity}"
        db="$(env_value POSTGRES_DB)"; db="${db:-trinity}"
    fi
    set_env_key DATABASE_URL "postgresql://${user}:$(env_value POSTGRES_PASSWORD)@postgres:5432/${db}"
    echo "Database is the bundled PostgreSQL (DATABASE_URL written to .env)."
}

ensure_database

# --- The ingress network's subnet is free (trinity-enterprise#873) ------------
# Hosted adds a third Docker network, trinity-proxy-network, on
# ${TRINITY_PROXY_PREFIX:-172.30.0}.0/24. On a host where another network
# already holds that range, `compose up` fails half-way with a bare "Pool
# overlaps" — after the old containers are already gone. Check first and say
# which network is in the way. The network this install already owns, with the
# same address plan, is fine (a re-run). Existing agent/platform networks are
# never touched, and no other prefix is picked silently: the reserved addresses
# the backend trusts are derived from it.
_ip4_int() {
    local a b c d
    IFS=. read -r a b c d <<<"$1"
    printf '%s' "$(( (a << 24) | (b << 16) | (c << 8) | d ))"
}
_cidr_range() {
    local addr="${1%/*}" len="${1#*/}" base size
    case "$1" in */*) ;; *) len=32 ;; esac
    base=$(_ip4_int "$addr")
    size=$(( 1 << (32 - len) ))
    base=$(( base & ~(size - 1) & 0xFFFFFFFF ))
    printf '%s %s' "$base" "$(( base + size - 1 ))"
}
preflight_proxy_network() {
    [ "$HOSTED" = "1" ] || return 0
    local prefix want lo hi line name subnet gw range s_lo s_hi problems=()
    prefix="${TRINITY_PROXY_PREFIX:-$(env_value TRINITY_PROXY_PREFIX)}"
    prefix="${prefix:-172.30.0}"
    if ! [[ "$prefix" =~ ^(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])(\.(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])){2}$ ]]; then
        echo "ERROR: TRINITY_PROXY_PREFIX='${prefix}' must be three decimal octets, e.g. 172.30.0." >&2
        return 1
    fi
    want="${prefix}.0/24"
    read -r lo hi <<<"$(_cidr_range "$want")"
    while IFS='|' read -r name subnet gw range; do
        case "$subnet" in *.*/*) ;; *) continue ;; esac
        # Newer engines print an unset gateway/range as "invalid IP/Prefix".
        case "$gw" in invalid*) gw="" ;; esac
        case "$range" in invalid*) range="" ;; esac
        read -r s_lo s_hi <<<"$(_cidr_range "$subnet")"
        [ "$s_lo" -le "$hi" ] && [ "$lo" -le "$s_hi" ] || continue
        if [ "$name" = "trinity-proxy-network" ]; then
            [ "$subnet" = "$want" ] && [ "$gw" = "${prefix}.1" ] && [ "$range" = "${prefix}.128/25" ] && continue
            problems+=("trinity-proxy-network exists with subnet ${subnet}, gateway ${gw:-none}, range ${range:-none}; this install expects ${want}, gateway ${prefix}.1, range ${prefix}.128/25")
        else
            problems+=("Docker network '${name}' already uses ${subnet}, which overlaps ${want}")
        fi
    done < <(docker network ls -q | xargs -r docker network inspect \
                -f '{{.Name}}{{range .IPAM.Config}}|{{.Subnet}}|{{.Gateway}}|{{.IPRange}}{{end}}' 2>/dev/null \
             | awk -F'|' '{ for (i = 2; i + 2 <= NF; i += 3) print $1 "|" $i "|" $(i+1) "|" $(i+2) }')
    # Same name, but no IPv4 range overlapping ours at all: a stale network
    # from another address plan.
    if [ ${#problems[@]} -eq 0 ] && docker network inspect trinity-proxy-network >/dev/null 2>&1 \
        && ! docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' trinity-proxy-network 2>/dev/null \
             | tr ' ' '\n' | grep -qx "$want"; then
        problems+=("trinity-proxy-network exists with a different subnet; this install expects ${want}")
    fi
    if [ ${#problems[@]} -gt 0 ]; then
        echo "ERROR: the ingress network (trinity-enterprise#873) cannot be created:" >&2
        for _p in "${problems[@]}"; do echo "   • ${_p}" >&2; done
        echo "   Choose a free /24 with TRINITY_PROXY_PREFIX in .env (e.g. TRINITY_PROXY_PREFIX=172.31.250)," >&2
        echo "   or remove the conflicting network if nothing uses it, then re-run. Nothing was changed." >&2
        return 1
    fi
}
preflight_proxy_network || exit 1

if [ "$HOSTED" = "1" ]; then
    echo "Pulling platform images (tag: ${TRINITY_IMAGE_TAG})..."
    # Tailored fatal, matching the agent-base pull one screen above. Bare, this
    # died on `set -e` with a raw Compose error on precisely the install least
    # equipped to read one — and its two likeliest causes (a tag not published
    # yet, GHCR denying an anonymous pull because a package is still private)
    # both surface as messages that name neither.
    if ! docker compose "${COMPOSE_FILES[@]}" pull; then
        echo ""
        echo "ERROR: could not pull the platform images at tag '${TRINITY_IMAGE_TAG}'."
        echo "       Most likely one of:"
        echo "         • the tag does not exist — check TRINITY_IMAGE_TAG against"
        echo "           https://github.com/abilityai/trinity/releases (both 'v0.9.0'"
        echo "           and '0.9.0' are published for the same digest);"
        echo "         • 'denied' / 'unauthorized' — the GHCR package is not public;"
        echo "           report it, it is a publishing fault, not yours;"
        echo "         • no network route to ghcr.io."
        echo "       Hosted mode does not fall back to building — that is the 5-10"
        echo "       minute first boot it exists to avoid. Drop --hosted to build"
        echo "       from source instead."
        exit 1
    fi
    echo ""
fi

echo "Starting services..."
docker compose "${COMPOSE_FILES[@]}" up -d

# Read FRONTEND_PORT from .env or use default (needed for the serving check + URL).
FRONTEND_PORT=${FRONTEND_PORT:-$(env_value FRONTEND_PORT)}
FRONTEND_PORT=${FRONTEND_PORT:-80}

# Verify the stack is actually SERVING, not just "containers started" (#39).
# Poll the backend health endpoint (authoritative — it's up only after DB
# migrations + lifespan init) and the Web UI. Bounded so a wedged boot doesn't
# hang an agent-run install forever; a timeout downgrades to a warning, not a
# hard failure, because the containers may still be finishing (image pulls, etc).
echo ""
echo "Waiting for the stack to come up (migrations + health)..."
SERVING_OK=0
_deadline=$(( $(date +%s) + 180 ))
while [ "$(date +%s)" -lt "$_deadline" ]; do
    if curl -fsS -m 3 "http://localhost:8000/health" >/dev/null 2>&1; then
        SERVING_OK=1
        break
    fi
    sleep 3
    printf '.'
done
echo ""

# --- Re-render Caddy after a healthy upgrade (trinity-enterprise#873) ---------
# On a host whose Caddy Trinity provisioned, the new web image's PROXY-protocol
# listener is what lets Caddy hand nginx each visitor's own address. Switch to
# it here, automatically — no `--caddy-only` step — once the backend is healthy
# and the web listener answers, using the address and provenance the site phase
# recorded. provision_caddyfile probes the listener itself: an older web image
# keeps the ordinary listener with a warning, and an unchanged config never
# restarts Caddy. Still under the provisioning lock taken above.
if [ "$MANAGED_CADDY" = "1" ]; then
    if [ "$SERVING_OK" = "1" ]; then
        _web_ready=0
        _deadline=$(( $(date +%s) + 90 ))
        while [ "$(date +%s)" -lt "$_deadline" ]; do
            if curl -fsS -m 3 -o /dev/null "http://127.0.0.1:${FRONTEND_PORT}/" 2>/dev/null; then
                _web_ready=1
                break
            fi
            sleep 3
        done
        if [ "$_web_ready" = "1" ]; then
            # Give the protected listener the same grace the ordinary one had.
            provision_wait_for_proxy_listener "$(provision_proxy_port)" || true
            echo "Reconfiguring Caddy for this release..."
            provision_caddyfile "$(cat /etc/trinity/public-ip)" "$(env_value TRINITY_INSTALL_SOURCE)" \
                || echo "⚠️  Caddy was not reconfigured (see above); the previous configuration is still serving." >&2
            provision_tailnet_switch
        else
            echo "⚠️  The web container did not answer on 127.0.0.1:${FRONTEND_PORT} — Caddy left as it was." >&2
            echo "    Re-run ./scripts/deploy/start.sh --hosted once it is up." >&2
        fi
    else
        echo "⚠️  The stack is not healthy yet — Caddy left as it was. Re-run start.sh --hosted once it is." >&2
    fi
fi

echo ""
echo "====================================="
if [ "$SERVING_OK" = "1" ]; then
    echo "Trinity Agent Platform - Ready! ✅"
else
    echo "Trinity Agent Platform - Started (not yet serving) ⚠️"
fi
echo "====================================="
echo ""
if [ "$SERVING_OK" != "1" ]; then
    echo "⚠️  The backend health check at http://localhost:8000/health did not"
    echo "    respond within 180s. Containers are up but may still be initializing"
    if [ "$HOSTED" = "1" ]; then
        echo "    (image pulls / migrations). Check:  docker compose -f docker-compose.hosted.yml logs -f backend"
    else
        echo "    (first-run image build / migrations). Check:  docker compose logs -f backend"
    fi
    echo "    Re-running start.sh is safe once it settles."
    echo ""
fi

# Web UI URL (used in the summary below).
if [ "$FRONTEND_PORT" = "80" ]; then
    WEB_UI_URL="http://localhost"
else
    WEB_UI_URL="http://localhost:$FRONTEND_PORT"
fi

echo "Access points:"
echo "  - Web UI:       ${WEB_UI_URL}"
echo "  - Backend API:  http://localhost:8000/docs"
# trinity-enterprise#1101: where an MCP client connects depends on the raw
# port's bind (shell over .env, as compose resolves it). Loopback means the
# web door's /mcp is the way in, and only once External MCP access is on.
_mcp_bind="${MCP_BIND_ADDRESS:-$(env_value MCP_BIND_ADDRESS)}"
case "$_mcp_bind" in
    127.0.0.1|::1|localhost)
        echo "  - MCP Server:   ${WEB_UI_URL}/mcp once an admin turns on External MCP access (Settings → MCP Keys); the container port is published on ${_mcp_bind} only" ;;
    ""|0.0.0.0|::)
        echo "  - MCP Server:   http://localhost:8080/mcp"
        echo "                  (clients off this host need External MCP access on: Settings → MCP Keys)" ;;
    *:*)
        echo "  - MCP Server:   http://[${_mcp_bind}]:8080/mcp"
        echo "                  (clients off this host need External MCP access on: Settings → MCP Keys)" ;;
    *)
        echo "  - MCP Server:   http://${_mcp_bind}:8080/mcp"
        echo "                  (clients off this host need External MCP access on: Settings → MCP Keys)" ;;
esac
echo ""

# --- Next steps card (#39) ----------------------------------------------------
echo "── Your next steps ──────────────────────────────────────────────────────"
echo ""
echo "  1. Open the Web UI:  ${WEB_UI_URL}"
if [ -n "$GENERATED_ADMIN_PASSWORD" ]; then
    echo "     Log in as 'admin' with this AUTO-GENERATED password (save it now —"
    echo "     it is stored in .env as ADMIN_PASSWORD and won't be shown again):"
    echo ""
    echo "         admin / ${GENERATED_ADMIN_PASSWORD}"
    echo ""
elif [ "$ADMIN_IN_BROWSER" = "1" ] && [ "$(env_value ADMIN_PASSWORD_SOURCE)" = "instance-id" ]; then
    # #3004: the browser is the only way in, gated on the EC2 instance ID.
    echo "     No admin account exists yet: open it and create one with this"
    echo "     server's EC2 instance ID (AWS console → EC2 → Instances) and a"
    echo "     password. Already done? Sign in with that password."
elif [ "$ADMIN_IN_BROWSER" = "1" ]; then
    # ent#580: there is no password to show. The browser is the only way in.
    echo "     No admin account exists yet: the first person to open it creates one"
    echo "     (email + password). Do that now — until then, anyone who can reach"
    echo "     this instance can. Already done? Sign in with that password."
else
    # #2381: this used to say "then complete the first-run setup wizard". The
    # wizard only appears on an install with no admin account; setting
    # ADMIN_PASSWORD (which this script requires) provisions one at boot, so
    # there is no wizard to complete. Binding a sign-in email is now a normal
    # post-login action in Settings, not a first-run gate.
    echo "     Log in as 'admin' with the ADMIN_PASSWORD from your .env."
    echo "     Then bind a sign-in email in Settings → General (optional, but it"
    echo "     lets you sign in by email instead of the fixed 'admin' username)."
fi
echo "  2. Install the agent-dev plugins (in Claude Code):"
echo "         /plugin marketplace add abilityai/abilities"
echo "         /plugin install trinity@abilityai"
echo "     then run  /trinity:onboard  to build & connect your first agent."
echo "  3. Or create an agent straight from the UI: Create Agent → pick a template."
if [ "$MODEL_KEY_MISSING" = "1" ]; then
    echo ""
    echo "  ⚠️  No model API key detected in .env — agents can't run until you set one."
    echo "     Add ANTHROPIC_API_KEY=... (or GOOGLE_API_KEY / a Claude subscription"
    echo "     token) to .env and re-run start.sh, or connect Claude in the setup steps"
    echo "     that open the first time you log in."
fi
echo ""
# #2885: one ask, at the moment it just worked. Raw URL on its own line so it is
# copyable in every terminal and linkified in modern ones. Prints on every start
# by design — one line in a card that already repeats is not a nag.
echo "  ⭐ If this was easy, star the repo — it's how other people find Trinity:"
echo "     https://github.com/abilityai/trinity"
echo ""
echo "─────────────────────────────────────────────────────────────────────────"
echo ""
# #2280: hosted installs have no build context, so the stale-image remedy is a
# pull, not a build — and every compose command needs the explicit -f, since
# hosted deliberately opts out of the default file merge. Printing the dev
# commands to a hosted operator sends them at a `build` that cannot work.
if [ "$HOSTED" = "1" ]; then
    _cf="-f docker-compose.hosted.yml"
    echo "To view logs:      docker compose ${_cf} logs -f"
    echo "To stop services:  docker compose ${_cf} stop"
    echo "  (use 'stop', NOT 'down' — 'down' destroys agent containers)"
    echo ""
    echo "To upgrade: set TRINITY_IMAGE_TAG to the release you want, then re-run"
    echo "this script with --hosted. It re-pulls the platform images AND the agent"
    echo "base image; a plain 'docker compose ${_cf} pull' skips the base image,"
    echo "which is not a compose service, and leaves agents on the old runtime."
    echo "Currently pinned to: TRINITY_IMAGE_TAG=${TRINITY_IMAGE_TAG}"
    if [ "$TRINITY_IMAGE_TAG" = "latest" ]; then
        echo "  ⚠️  'latest' moves on every Trinity release. Pin a version on any"
        echo "     install you intend to keep, or your next run is an unscheduled"
        echo "     upgrade:"
        echo "         echo 'TRINITY_IMAGE_TAG=v0.9.0' >> .env"
        echo "     (.env, not the shell — that is where the pin survives a reboot"
        echo "      and whoever runs the upgrade next.)"
    fi
    echo ""
else
    echo "To view logs:      docker compose logs -f"
    echo "To stop services:  docker compose stop"
    echo "  (use 'stop', NOT 'down' — 'down' destroys agent containers)"
    echo ""
    echo "Just pulled new code? If services fail with ModuleNotFoundError or"
    echo "the UI shows 'Disconnected', the platform images may be stale —"
    echo "rebuild with:  docker compose build && docker compose up -d"
    echo "(See docs/DEPLOYMENT.md → Troubleshooting → Stale platform images.)"
    echo ""
fi

