import sys
import tempfile
import unittest
from pathlib import Path

from virtuoso.process import ProcessControl, ProcessRunner


class ProcessRunnerTests(unittest.TestCase):
    def test_success_output_and_timeout(self):
        runner = ProcessRunner()
        success = runner.run(
            [sys.executable, "-c", "print('ok')"], actor="test", timeout_seconds=1
        )
        self.assertTrue(success.success)
        self.assertEqual(success.stdout.strip(), "ok")

        timeout = runner.run(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            actor="test",
            timeout_seconds=0.05,
        )
        self.assertEqual(timeout.error_type, "timeout")

    def test_unavailable_executable_is_controlled(self):
        result = ProcessRunner().run(
            ["virtuoso-command-that-does-not-exist"], actor="missing"
        )
        self.assertFalse(result.success)
        self.assertEqual(result.error_type, "unavailable")

    def test_process_control_reports_pid_heartbeat_and_cancels(self):
        seen = {"pid": None, "heartbeats": 0, "cancel": False}

        def heartbeat():
            seen["heartbeats"] += 1
            seen["cancel"] = True

        result = ProcessRunner().run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            actor="controlled",
            timeout_seconds=5,
            control=ProcessControl(
                on_started=lambda pid: seen.__setitem__("pid", pid),
                on_heartbeat=heartbeat,
                is_cancel_requested=lambda: seen["cancel"],
                heartbeat_seconds=0.1,
                cancel_grace_seconds=0.1,
            ),
        )

        self.assertIsInstance(seen["pid"], int)
        self.assertGreaterEqual(seen["heartbeats"], 1)
        self.assertEqual(result.error_type, "cancelled")

    @unittest.skipUnless(sys.platform != "win32", "POSIX signal behavior")
    def test_cancel_forces_process_that_ignores_termination(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            script = (
                "import pathlib, signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"pathlib.Path({str(ready)!r}).write_text('ready'); "
                "time.sleep(10)"
            )
            result = ProcessRunner().run(
                [sys.executable, "-c", script],
                actor="forced-cancel",
                timeout_seconds=5,
                control=ProcessControl(
                    is_cancel_requested=ready.exists,
                    cancel_grace_seconds=0.05,
                ),
            )
        self.assertEqual(result.error_type, "cancelled")
        self.assertEqual(result.exit_code, -9)


if __name__ == "__main__":
    unittest.main()
