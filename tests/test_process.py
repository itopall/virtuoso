import sys
import unittest

from virtuoso.process import ProcessRunner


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


if __name__ == "__main__":
    unittest.main()
