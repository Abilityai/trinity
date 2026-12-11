#!/bin/sh
# Render the frontend nginx configuration, then run nginx (trinity-enterprise#873).
#
# nginx.conf is a template with exactly ONE substitution: ${TRINITY_PROXY_GATEWAY},
# the bridge gateway address the protected :8082 listener accepts a PROXY
# header's client address from. Nothing else is expanded — every nginx
# `$variable` in the file is left exactly as written — and the value must be a
# literal IPv4 address, so an environment value can never inject configuration.
# A bad value stops the container rather than starting nginx with a guess.
set -eu

TEMPLATE="${TRINITY_NGINX_TEMPLATE:-/etc/nginx/trinity/nginx.conf.template}"
OUTPUT="${TRINITY_NGINX_OUTPUT:-/etc/nginx/generated/default.conf}"
GATEWAY="${TRINITY_PROXY_GATEWAY:-}"

valid_ipv4() {
    case "$1" in
        *[!0-9.]*|.*|*.|*..*) return 1 ;;
    esac
    old_ifs="$IFS"; IFS=.
    # shellcheck disable=SC2086
    set -- $1
    IFS="$old_ifs"
    [ "$#" -eq 4 ] || return 1
    for octet in "$@"; do
        case "$octet" in
            0|[1-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-5]) ;;
            *) return 1 ;;
        esac
    done
}

if ! valid_ipv4 "$GATEWAY"; then
    echo "render-nginx: TRINITY_PROXY_GATEWAY='${GATEWAY}' is not an IPv4 address; refusing to start" >&2
    exit 1
fi
if [ "$(grep -c '\${TRINITY_PROXY_GATEWAY}' "$TEMPLATE")" != "1" ]; then
    echo "render-nginx: ${TEMPLATE} must contain exactly one \${TRINITY_PROXY_GATEWAY}" >&2
    exit 1
fi

sed "s/\${TRINITY_PROXY_GATEWAY}/${GATEWAY}/" "$TEMPLATE" > "${OUTPUT}.tmp"
mv -f "${OUTPUT}.tmp" "$OUTPUT"

# --- the vendor hosts in the Content-Security-Policy (#4499) -----------------
# security-headers.conf allows the browser to reach two vendor-operated hosts:
# the docs Q&A service (the help widget's Ask tab) and the report intake (its
# Bug / Feature / Feedback tabs). When the operator switched a channel off —
# ASK_TRINITY_ENABLED=false, BUG_REPORTING_ENABLED=false, or DO_NOT_TRACK set to
# anything but 0 / empty / false — its host is taken out of the served policy,
# so the browser refuses the request whatever the page tries.
# Only the two fixed strings below are ever removed; no environment VALUE is
# written into the configuration, so a setting can never inject a directive.
HEADERS_SOURCE="${TRINITY_HEADERS_SOURCE:-/etc/nginx/security-headers.conf}"
HEADERS_OUTPUT="${TRINITY_HEADERS_OUTPUT:-/etc/nginx/generated/security-headers.conf}"
DOCS_QA_HOST='https://us-central1-mcp-server-project-455215.cloudfunctions.net'
REPORT_INTAKE_HOST='https://intake.abilityai.dev'

switched_off() {  # $1 = the channel's own switch value
    case "$(printf '%s' "${DO_NOT_TRACK:-0}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
        0|''|false) ;;
        *) return 0 ;;
    esac
    [ "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" = "false" ]
}

cp "$HEADERS_SOURCE" "${HEADERS_OUTPUT}.tmp"
if switched_off "${ASK_TRINITY_ENABLED:-true}"; then
    sed -i "s| ${DOCS_QA_HOST}||g" "${HEADERS_OUTPUT}.tmp"
fi
if switched_off "${BUG_REPORTING_ENABLED:-true}"; then
    sed -i "s| ${REPORT_INTAKE_HOST}||g" "${HEADERS_OUTPUT}.tmp"
fi
mv -f "${HEADERS_OUTPUT}.tmp" "$HEADERS_OUTPUT"

# --- the request-header buffers ----------------------------------------------
# An authenticating reverse proxy in front of Trinity (oauth2-proxy and the
# like) keeps its session in cookies split into chunks of up to 4 KB, plus one
# CSRF cookie per sign-in it starts; with the cookies other applications set on
# a parent domain, the Cookie header passes nginx's default 4 x 8k and every
# request fails with "400 Request Header Or Cookie Too Large". The shared server
# body includes this file, so both listeners read headers with these buffers.
# TRINITY_CLIENT_HEADER_BUFFER_SIZE picks one of four sizes (default 32k); the
# variable's value is never copied into the configuration, only one of the
# fixed lines below, and any other value stops the container.
BUFFERS_OUTPUT="${TRINITY_CLIENT_HEADER_BUFFERS_OUTPUT:-$(dirname "$HEADERS_OUTPUT")/client-header-buffers.conf}"
case "$(printf '%s' "${TRINITY_CLIENT_HEADER_BUFFER_SIZE:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')" in
    8k)      BUFFERS_LINE='large_client_header_buffers 4 8k;' ;;
    16k)     BUFFERS_LINE='large_client_header_buffers 4 16k;' ;;
    32k|'')  BUFFERS_LINE='large_client_header_buffers 4 32k;' ;;
    64k)     BUFFERS_LINE='large_client_header_buffers 4 64k;' ;;
    *)
        echo "render-nginx: TRINITY_CLIENT_HEADER_BUFFER_SIZE must be 8k, 16k, 32k or 64k; refusing to start" >&2
        exit 1 ;;
esac
printf '# Written by render-nginx.sh at start; see TRINITY_CLIENT_HEADER_BUFFER_SIZE.\n%s\n' "$BUFFERS_LINE" > "${BUFFERS_OUTPUT}.tmp"
mv -f "${BUFFERS_OUTPUT}.tmp" "$BUFFERS_OUTPUT"

# --- the setup page's headers (trinity-enterprise#1312) ------------------------
# The /setup location sends `Referrer-Policy: no-referrer` itself, so it needs
# the served headers WITHOUT their own Referrer-Policy line (two policies would
# be resolved differently by different browsers). Derived from the rendered copy
# above, so the vendor-host switches apply here too. Written beside it, in
# /etc/nginx/generated/security-headers-noreferrer.conf by default.
NOREFERRER_OUTPUT="${TRINITY_HEADERS_NOREFERRER_OUTPUT:-$(dirname "$HEADERS_OUTPUT")/security-headers-noreferrer.conf}"
if [ "$(grep -c '^[[:space:]]*add_header Referrer-Policy ' "$HEADERS_OUTPUT")" != "1" ]; then
    echo "render-nginx: ${HEADERS_SOURCE} must set exactly one Referrer-Policy" >&2
    exit 1
fi
grep -v '^[[:space:]]*add_header Referrer-Policy ' "$HEADERS_OUTPUT" > "${NOREFERRER_OUTPUT}.tmp"
mv -f "${NOREFERRER_OUTPUT}.tmp" "$NOREFERRER_OUTPUT"

[ "$#" -gt 0 ] || set -- nginx -g "daemon off;"
exec "$@"
