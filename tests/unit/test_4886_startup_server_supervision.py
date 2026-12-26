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


def _has_bash_44() -> bool:
    result = subprocess.run(
        [
            "bash",
            "-c",
            "(( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) ))",
        ],
        check=False,
    )
    return result.returncode == 0


@unittest.skipUnless(
    Path("/proc/self/cmdline").exists() and _has_bash_44(),
    "requires Linux /proc and bash >= 4.4",
)
class StartupTest(unittest.TestCase):
    def run_startup(
        self,
        *,
        restart=False,
        delayed=False,
        extra_replacement=False,
        python_flags="",
        enabled=True,
    ):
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
                "import os, time\n"
                "from pathlib import Path\n"
                "with (Path(__file__).parent / 'pids').open('a') as log:\n"
                "    print(f\"{os.getpid()} {os.environ.get('HOOK_ENV', '')}\", file=log, flush=True)\n"
                "while True:\n"
                "    time.sleep(1)\n"
            )
            kill_server = (
                "while [ ! -s pids ]; do sleep 0.01; done\n"
                "read -r original _ < pids\n"
                'kill "$original"\n'
                'while kill -0 "$original" 2>/dev/null; do sleep 0.01; done\n'
            )
            flags = f"{python_flags} " if python_flags else ""
            launch_one = f"HOOK_ENV=preserved nohup python3 {flags}{server} >/dev/null 2>&1 &\n"
            if delayed:
                hook_body = (
                    "(\n"
                    "  sleep 0.3\n"
                    + kill_server
                    + "  sleep 0.2\n"
                    + f"  {launch_one}"
                    + ") >/dev/null 2>&1 &\n"
                    + "exit 7\n"
                )
            else:
                replacement = ""
                if restart:
                    replacement = (
                        launch_one
                        + 'while [ "$(wc -l < pids)" -lt 2 ]; do sleep 0.01; done\n'
                    )
                    if extra_replacement:
                        replacement += (
                            launch_one
                            + 'while [ "$(wc -l < pids)" -lt 3 ]; do sleep 0.01; done\n'
                        )
                hook_body = (
                    (kill_server if enabled else "")
                    + replacement
                    + "exit 7\n"
                )

            hook = directory / ".trinity/setup.sh"
            hook.write_text(hook_body)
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
                    env={
                        **os.environ,
                        "ENABLE_AGENT_UI": str(enabled).lower(),
                        "AGENT_SERVER_REPLACEMENT_GRACE_TENTHS": "15",
                    },
                )
                try:
                    expect_survive = ((restart or delayed) and not extra_replacement) or not enabled
                    if expect_survive:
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
                            while "adopting replacement for supervision" not in out.read_text():
                                if (
                                    process.poll() is not None
                                    or time.monotonic() >= deadline
                                ):
                                    self.fail(out.read_text())
                                time.sleep(0.02)
                            entries = [
                                line.split()
                                for line in (directory / "pids").read_text().splitlines()
                            ]
                            self.assertEqual(len(entries), 2, out.read_text())
                            original = int(entries[0][0])
                            replacement_pid = int(entries[1][0])
                            self.assertEqual(entries[1][1], "preserved")
                            self.assertIn(f"(pid {replacement_pid})", out.read_text())
                            cmdline = Path(f"/proc/{original}/cmdline")
                            self.assertNotIn(
                                os.fsencode(server),
                                cmdline.read_bytes() if cmdline.exists() else b"",
                            )
                            os.kill(replacement_pid, signal.SIGTERM)
                            self.assertEqual(process.wait(timeout=5), 1)
                        else:
                            self.assertFalse((directory / "pids").exists())
                    else:
                        self.assertEqual(process.wait(timeout=8), 143)
                        if extra_replacement:
                            self.assertIn(
                                "refusing to guess which to supervise",
                                out.read_text(),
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

    def test_4886_supervises_server_after_delayed_background_replacement(self):
        self.run_startup(delayed=True, python_flags="-u")

    def test_4886_retains_failure_when_hook_leaves_no_server(self):
        self.run_startup()

    def test_4886_refuses_to_adopt_when_multiple_replacements_exist(self):
        self.run_startup(restart=True, extra_replacement=True)

    def test_4886_ui_disabled_keeps_container_alive(self):
        self.run_startup(enabled=False)


if __name__ == "__main__":
    unittest.main()
