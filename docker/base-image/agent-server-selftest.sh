#!/bin/bash
# abilityai/trinity#5416: build-time check of the agent server's code under /app.
#
# Run by the image build as `developer`, the user every agent turn runs as,
# after the last step that changes the image, and removed by the same step.
# It fails the build unless:
#   1. everything under /app is owned by root and nothing there is writable by
#      this user;
#   2. the bytecode compiled at build is current for every module, so the
#      server never needs to write `__pycache__` (compileall run as this user
#      rewrites only stale files, and a write here fails);
#   3. the agent server starts from these files and answers GET /health with
#      status "healthy";
#   4. starting it left no file behind outside /tmp: anything it wrote here
#      would be baked into the image, and into every new agent's home.
set -euo pipefail

APP_DIR=/app
PORT=18765

fail() {
    echo "[agent-server-selftest] FAIL: $*" >&2
    exit 1
}

[ "$(id -u)" != "0" ] || fail "run as the agent user, not root"
[ -d "$APP_DIR" ] || fail "$APP_DIR is not a folder"

# 1. Root-owned and not writable by this user.
not_root="$(find "$APP_DIR" \( ! -user root -o ! -group root \) -print -quit)"
[ -z "$not_root" ] || fail "not owned by root:root: $not_root"
writable="$(find "$APP_DIR" -writable -print -quit)"
[ -z "$writable" ] || fail "writable by $(id -un): $writable"
echo "[agent-server-selftest] $APP_DIR is root-owned and not writable by $(id -un)"

# 2. Bytecode is current.
python3 -m compileall -q "$APP_DIR/agent_server" >/dev/null \
    || fail "bytecode under $APP_DIR/agent_server is missing or stale and cannot be written at run time"

# 3. The server starts and answers /health.
work="$(mktemp -d)"
# Every path, size and mtime this user can see. `find` exits non-zero on the
# folders it may not read (/root), the same ones before and after.
snapshot() {
    { find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /tmp \) -prune \
        -o -printf '%p %s %T@\n' 2>/dev/null || true; } | sort
}
snapshot > "$work/before"

TRINITY_ORPHAN_SWEEP_DISABLED=1 AGENT_SERVER_PORT="$PORT" \
    python3 "$APP_DIR/agent-server.py" > "$work/server.log" 2>&1 &
pid=$!
healthy=""
for _ in $(seq 1 60); do
    if curl -fsS -o "$work/health.json" --max-time 5 "http://127.0.0.1:${PORT}/health" 2>/dev/null; then
        healthy=1
        break
    fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
done
kill "$pid" 2>/dev/null || true
wait "$pid" 2>/dev/null || true
if [ -z "$healthy" ]; then
    tail -40 "$work/server.log" >&2 || true
    fail "the agent server did not answer /health"
fi
python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])).get("status") != "healthy")' \
    "$work/health.json" || fail "/health did not report healthy: $(head -c 300 "$work/health.json")"
echo "[agent-server-selftest] the agent server started and /health answered healthy"

# 4. Nothing left behind.
snapshot > "$work/after"
if ! diff -q "$work/before" "$work/after" >/dev/null; then
    diff "$work/before" "$work/after" | head -20 >&2 || true
    fail "starting the agent server changed files outside /tmp; they would be baked into the image"
fi
rm -rf "$work"
echo "[agent-server-selftest] ok"
