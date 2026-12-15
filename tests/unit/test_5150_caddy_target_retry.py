"""#5150 — one failed probe does not leave a fresh install on the plain listener.

Two defects, both held here.

The probe wrote its PROXY v2 header with a bare `printf >&3`. bash line-buffers
printf and the v2 signature holds four newlines, so the 28-byte header reached
the socket as five writes. nginx parses the header out of its FIRST read and
answers a partial one with `broken header: ""` and a reset, so the probe failed
whenever nginx read between two of those writes. The probe now sends header and
request as one write.

`provision_caddy_target` asked the listener once, after the wait had already
seen it answer, and that single answer chose the listener until the next
start.sh run. A published listener is now asked up to three times. A web
container that does not publish the listener (an older image) is asked once and
never waited on.
"""
from __future__ import annotations

import socket
import subprocess
import threading
from pathlib import Path

from unit import test_ent873_caddy_upgrade as h

_START = Path(__file__).resolve().parents[2] / "scripts" / "deploy" / "start.sh"

listener = h.listener


# --- The probe: header and request arrive in one read ------------------------

class _FirstReadListener:
    """Answers 200 only when its first read holds the whole PROXY v2 header,
    the way nginx's `listen ... proxy_protocol` does; otherwise closes."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.short_first_reads = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    data = conn.recv(4096)
                    if not data.startswith(h.PROXY_V2_TCP4_LOOPBACK):
                        self.short_first_reads += 1
                        continue
                    while b"\r\n\r\n" not in data[28:]:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass


def test_the_probe_header_is_never_split_across_reads() -> None:
    # The five-write probe failed about 4 of 100 runs against this listener and
    # 701 of 3000 against nginx 1.28.
    srv = _FirstReadListener()
    try:
        failed = sum(h._probe(srv.port).returncode != 0 for _ in range(100))
    finally:
        srv.sock.close()
    assert (failed, srv.short_first_reads) == (0, 0)


# --- provision_caddy_target, with the listener as an explicit input ----------

def _target(ready_on_call: int, published: bool) -> tuple[str, str, int, int]:
    """Run provision_caddy_target with the probe answering from call N
    (0 = never). Returns (stdout, stderr, probe calls, sleeps)."""
    src = _START.read_text()

    def fn(name: str) -> str:
        start = src.index(f"{name}() {{")
        return src[start : src.index("\n}\n", start) + 3]

    harness = (
        fn("provision_proxy_port") + fn("provision_caddy_target")
        + "env_value() { :; }\n"
        + "calls=0; sleeps=0\n"
        + 'provision_proxy_listener_ready() { calls=$((calls+1)); [ "$PUBLISHED" = 1 ] && [ "$READY_ON" -gt 0 ] && [ "$calls" -ge "$READY_ON" ]; }\n'
        + 'provision_proxy_listener_published() { [ "$PUBLISHED" = 1 ]; }\n'
        + "sleep() { sleeps=$((sleeps+1)); }\n"
        # Not in a command substitution: the counters must survive the call.
        + 'provision_caddy_target > "$OUT"\n'
        + 'echo "$calls $sleeps"\n'
    )
    import tempfile
    with tempfile.NamedTemporaryFile() as out:
        proc = subprocess.run(
            ["bash", "-c", harness], capture_output=True, text=True, timeout=30,
            env={"PATH": "/usr/bin:/bin", "READY_ON": str(ready_on_call),
                 "PUBLISHED": "1" if published else "0", "OUT": out.name},
        )
        assert proc.returncode == 0, proc.stderr
        calls, sleeps = (int(x) for x in proc.stdout.split())
        return Path(out.name).read_text(), proc.stderr, calls, sleeps


def test_one_failed_probe_still_chooses_the_protected_listener() -> None:
    target, err, calls, _ = _target(ready_on_call=2, published=True)
    assert target == "18082 proxy"
    assert calls == 2
    assert err == ""


def test_a_listener_answering_at_once_is_probed_once_with_no_sleep() -> None:
    assert _target(ready_on_call=1, published=True) == ("18082 proxy", "", 1, 0)


def test_a_published_listener_that_never_answers_falls_back_after_three_probes() -> None:
    target, err, calls, sleeps = _target(ready_on_call=0, published=True)
    assert target == "8081 plain"
    assert "NOT yet passed through" in err
    assert (calls, sleeps) == (3, 2)


def test_a_web_image_without_the_listener_renders_plain_with_no_retry() -> None:
    target, err, calls, sleeps = _target(ready_on_call=1, published=False)
    assert target == "8081 plain"
    assert "NOT yet passed through" in err
    assert (calls, sleeps) == (1, 0)


# --- The install path, executed through the real start.sh --------------------

def test_the_wait_succeeds_the_next_probe_fails_once_and_caddy_is_still_protected(tmp_path, listener):
    """`start.sh --hosted --unattended` with the real probe wrapped so its
    second run fails: the first run is the wait's, the second is the render's."""
    root = h._scratch(tmp_path)
    probe = root / "scripts" / "deploy" / "probe-proxy-listener.sh"
    probe.rename(probe.with_name("probe-real.sh"))
    probe.write_text(
        "#!/bin/bash\n"
        'f="$TMPROOT/probe_calls"; n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$f"\n'
        '[ "$n" = 2 ] && exit 1\n'
        'exec "$(dirname "$0")/probe-real.sh" "$@"\n'
    )
    probe.chmod(0o755)
    srv = listener("proxy-200")
    r = h._install(tmp_path, "--hosted", "--unattended", root=root,
                   env={"CADDY_PROXY_PORT": str(srv.port), "DOCKER_PORT_OUT": f"127.0.0.1:{srv.port}"})
    assert r.proc.returncode == 0, r.proc.stdout[-3000:] + r.proc.stderr[-3000:]
    assert (root / "probe_calls").read_text().strip() == "3"
    assert h._protected(r.caddyfile, srv.port), r.caddyfile
    assert "NOT yet passed through" not in r.proc.stderr


def test_a_web_image_without_the_port_mapping_renders_plain_through_start_sh(tmp_path, listener):
    # The listener answers, and `docker port` shows no 8082 mapping: never probed.
    srv = listener("proxy-200")
    r = h._install(tmp_path, "--hosted", "--unattended", env={"CADDY_PROXY_PORT": str(srv.port)})
    assert r.proc.returncode == 0, r.proc.stdout[-3000:] + r.proc.stderr[-3000:]
    assert "reverse_proxy 127.0.0.1:8081 {" in r.caddyfile
    assert "proxy_protocol" not in r.caddyfile
    # start.sh's port preflight connects and sends nothing; no probe bytes arrive.
    assert not any(srv.received)
