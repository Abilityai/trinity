"""Exercise the startup server and setup hook blocks with real child processes."""

import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path


class StartupTest(unittest.TestCase):
    def run_startup(self, *, restart=False, enabled=True, resist=False):
        repo_root = Path(__file__).resolve().parents[2]
        startup = (repo_root / "docker/base-image/startup.sh").read_text()
        start = startup.index("# Start Agent Web Server (self-contained UI)")
        post_setup = startup.index("# === Encrypted credentials", start)
        supervise = startup.index(
            "# === The container lives as long as the agent server"
        )
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / ".trinity").mkdir()
            server = directory / "agent-server.py"
            server.write_text(
                "import os, signal, time\n"
                "from pathlib import Path\n"
                "if os.environ.get('RESIST'):\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "with (Path(__file__).parent / 'pids').open('a') as log:\n"
                "    print(os.getpid(), file=log)\n"
                "while True:\n"
                "    time.sleep(1)\n"
            )
            kill_server = (
                "while [ ! -s pids ]; do sleep 0.01; done\n"
                "read -r original < pids\n"
                'kill "$original"\n'
                'while kill -0 "$original" 2>/dev/null; do sleep 0.01; done\n'
            )
            replacement = (
                f"{'RESIST=1 ' if resist else ''}nohup python3 {server} &\n"
                'while [ "$(wc -l < pids)" -lt 2 ]; do sleep 0.01; done\n'
            )
            hook = directory / ".trinity/setup.sh"
            hook.write_text(
                (kill_server if enabled else "")
                + (replacement if restart else "")
                + "exit 7\n"
            )
            script = (
                (startup[start:post_setup] + startup[supervise:])
                .replace("/home/developer", tmp)
                .replace("/app/agent-server.py", str(server))
            )
            out = directory / "startup.log"
            with out.open("w") as log:
                process = subprocess.Popen(
                    ["bash", "-c", script],
                    cwd=directory,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env={**os.environ, "ENABLE_AGENT_UI": str(enabled).lower()},
                )
                try:
                    if (restart and not resist) or not enabled:
                        deadline = time.monotonic() + 8
                        while "Agent ready" not in out.read_text():
                            if (
                                process.poll() is not None
                                or time.monotonic() >= deadline
                            ):
                                self.fail(out.read_text())
                            time.sleep(0.01)
                        self.assertIsNone(process.poll(), out.read_text())
                        if enabled:
                            pids = directory / "pids"
                            while len(pids.read_text().splitlines()) < 3:
                                if (
                                    process.poll() is not None
                                    or time.monotonic() >= deadline
                                ):
                                    self.fail(out.read_text())
                                time.sleep(0.01)
                            original, replacement_pid, supervised = map(
                                int, pids.read_text().splitlines()
                            )
                            self.assertIn(f"(pid {supervised})", out.read_text())
                            for stale in (original, replacement_pid):
                                cmdline = Path(f"/proc/{stale}/cmdline")
                                self.assertNotIn(
                                    os.fsencode(server),
                                    cmdline.read_bytes() if cmdline.exists() else b"",
                                )
                            os.kill(supervised, signal.SIGTERM)
                            self.assertEqual(process.wait(timeout=3), 143)
                        else:
                            self.assertFalse((directory / "pids").exists())
                    else:
                        self.assertEqual(process.wait(timeout=8), 143)
                        if resist:
                            self.assertEqual(
                                len((directory / "pids").read_text().splitlines()), 2
                            )
                    status = json.loads(
                        (directory / ".trinity/setup-status.json").read_text()
                    )
                    self.assertEqual(status["exit_code"], 7)
                finally:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)

    def test_4886_supervises_server_after_hook_restarts_it(self):
        self.run_startup(restart=True)

    def test_4886_retains_failure_when_hook_leaves_no_server(self):
        self.run_startup()

    def test_4886_ui_disabled_keeps_container_alive(self):
        self.run_startup(enabled=False)

    def test_4886_does_not_launch_a_duplicate_when_replacement_refuses_to_exit(self):
        self.run_startup(restart=True, resist=True)


if __name__ == "__main__":
    unittest.main()
