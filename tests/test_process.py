import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from virtuoso.process import ProcessControl, ProcessRunner


class ProcessRunnerTests(unittest.TestCase):
    def test_replacement_environment_does_not_inherit_parent_values(self):
        with patch.dict(
            os.environ,
            {"VIRTUOSO_TEST_SECRET": "must-not-leak", "HOME": "/parent-home"},
        ):
            result = ProcessRunner().run(
                [
                    sys.executable,
                    "-c",
                    "import json,os; print(json.dumps(dict(os.environ)))",
                ],
                actor="sanitized-environment",
                environment={"HOME": "/critic-home", "LANG": "C.UTF-8"},
                inherit_environment=False,
            )

        self.assertTrue(result.success, result.stderr)
        child = json.loads(result.stdout)
        self.assertEqual(child["HOME"], "/critic-home")
        self.assertEqual(child["LANG"], "C.UTF-8")
        self.assertNotIn("VIRTUOSO_TEST_SECRET", child)

    def test_strict_output_decoding_rejects_invalid_utf8_without_changing_default(self):
        argv = [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(bytes([255]))",
        ]
        strict = ProcessRunner().run(
            argv, actor="strict-encoding", strict_output_encoding=True,
        )
        compatible = ProcessRunner().run(argv, actor="compatible-encoding")

        self.assertFalse(strict.success)
        self.assertEqual(strict.error_type, "invalid_encoding")
        self.assertTrue(compatible.success)
        self.assertEqual(compatible.stdout, "\ufffd")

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

    def test_bounded_streaming_capture_stops_huge_stdout_and_stderr(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                target = "sys.stdout.buffer" if stream == "stdout" else "sys.stderr.buffer"
                result = ProcessRunner().run(
                    [
                        sys.executable,
                        "-c",
                        f"import sys,time; {target}.write(b'x'*200000); "
                        f"{target}.flush(); time.sleep(10)",
                    ],
                    actor="bounded",
                    timeout_seconds=5,
                    max_stdout_bytes=4096,
                    max_stderr_bytes=4096,
                )
                self.assertEqual(result.error_type, "output_limit")
                self.assertLessEqual(len(result.stdout.encode()), 4096)
                self.assertLessEqual(len(result.stderr.encode()), 4096)
                self.assertLess(result.duration_seconds, 3)

    def test_bounded_capture_drains_both_streams_without_deadlock(self):
        result = ProcessRunner().run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('o'*3000); "
                "sys.stderr.write('e'*3000)",
            ],
            actor="bounded-success",
            timeout_seconds=2,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
        self.assertTrue(result.success)
        self.assertEqual(len(result.stdout), 3000)
        self.assertEqual(len(result.stderr), 3000)

    def test_invalid_capture_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            ProcessRunner().run(
                [sys.executable, "-c", "pass"],
                actor="invalid-limit",
                max_stdout_bytes=0,
            )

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

    @unittest.skipUnless(sys.platform != "win32", "POSIX signal behavior")
    def test_supervisor_shutdown_terminates_tracked_process_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            script = (
                "import pathlib, signal, time; "
                "running=True; "
                "signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__('running', False)); "
                f"pathlib.Path({str(ready)!r}).write_text('ready'); "
                "\nwhile running: time.sleep(0.02)"
            )
            result = ProcessRunner().run(
                [sys.executable, "-c", script],
                actor="supervisor-stop",
                timeout_seconds=5,
                control=ProcessControl(
                    is_shutdown_requested=ready.exists,
                    cancel_grace_seconds=1,
                ),
            )

        self.assertEqual(result.error_type, "supervisor_shutdown")
        self.assertEqual(result.exit_code, 0)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file descriptors")
    def test_child_does_not_inherit_open_parent_stdin(self):
        # Reproduces the M3 pilot hang: `codex exec` reads stdin to EOF when it
        # is not a TTY. With the parent's stdin an open pipe that never reaches
        # EOF, an inheriting child would block until the timeout.
        read_fd, write_fd = os.pipe()
        saved_stdin = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            result = ProcessRunner().run(
                [
                    sys.executable,
                    "-c",
                    "import sys; print(len(sys.stdin.buffer.read()))",
                ],
                actor="stdin-isolation",
                timeout_seconds=10,
            )
        finally:
            os.dup2(saved_stdin, 0)
            for fd in (saved_stdin, read_fd, write_fd):
                os.close(fd)

        self.assertTrue(result.success, result.stderr)
        self.assertIsNone(result.error_type)
        self.assertEqual(result.stdout.strip(), "0")


if __name__ == "__main__":
    unittest.main()
