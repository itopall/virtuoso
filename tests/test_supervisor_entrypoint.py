"""The ``python -m virtuoso.supervisor`` entrypoint: arguments, configuration
failures, ownership, signal-driven drain and exit codes.

Model-free and state-free: settings, service and supervisor are fakes, so no
projects root is read and no agent is started.
"""

import contextlib
import io
import signal
import unittest
from types import SimpleNamespace
from unittest import mock

from virtuoso import supervisor as entry
from virtuoso.configuration import ConfigurationError
from virtuoso.core.supervisor import SupervisorAlreadyRunning


class FakeSupervisor:
    def __init__(self, *, start_error=None, stop_result=True, last_error=None,
                 running_after_start=True, signal_on_start=None):
        self.start_error = start_error
        self.stop_result = stop_result
        self.last_error = last_error
        self.running_after_start = running_after_start
        self.signal_on_start = signal_on_start
        self.is_running = False
        self.started = 0
        self.stopped = 0

    def start(self):
        self.started += 1
        if self.start_error is not None:
            raise self.start_error
        self.is_running = self.running_after_start
        if self.signal_on_start is not None:
            signal.raise_signal(self.signal_on_start)

    def stop(self):
        self.stopped += 1
        self.is_running = False
        return self.stop_result


def _settings(enabled=True):
    return SimpleNamespace(supervisor_enabled=enabled, projects_root="/nonexistent/projects")


class SupervisorEntrypointTests(unittest.TestCase):
    def run_main(self, argv=None, *, settings=None, supervisor=None, settings_error=None,
                 service_error=None):
        out, err = io.StringIO(), io.StringIO()
        from_env = mock.Mock(return_value=settings or _settings())
        if settings_error is not None:
            from_env.side_effect = settings_error
        create_service = mock.Mock(return_value=object())
        if service_error is not None:
            create_service.side_effect = service_error
        create_supervisor = mock.Mock(return_value=supervisor or FakeSupervisor())
        with mock.patch.object(entry.Settings, "from_environment", from_env), \
                mock.patch.object(entry, "create_service", create_service), \
                mock.patch.object(entry, "create_supervisor", create_supervisor), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entry.main(argv)
        return code, out.getvalue(), err.getvalue(), create_service, create_supervisor

    def test_help_prints_usage_without_reading_configuration(self):
        code, out, _, create_service, _ = self.run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Usage: python -m virtuoso.supervisor", out)
        create_service.assert_not_called()

    def test_unknown_arguments_exit_2(self):
        code, _, err, create_service, _ = self.run_main(["--bogus", "x"])
        self.assertEqual(code, 2)
        self.assertIn("Unknown supervisor arguments: --bogus x", err)
        create_service.assert_not_called()

    def test_disabled_supervisor_exits_2_before_building_the_service(self):
        code, _, err, create_service, _ = self.run_main(settings=_settings(enabled=False))
        self.assertEqual(code, 2)
        self.assertIn("disabled by configuration", err)
        create_service.assert_not_called()

    def test_configuration_errors_exit_2(self):
        for error in (ConfigurationError("bad"), OSError("io"), ValueError("value")):
            with self.subTest(error=type(error).__name__):
                code, _, err, _, _ = self.run_main(settings_error=error)
                self.assertEqual(code, 2)
                self.assertIn("Supervisor configuration failed", err)

    def test_service_construction_error_exits_2(self):
        code, _, err, _, create_supervisor = self.run_main(service_error=OSError("no root"))
        self.assertEqual(code, 2)
        self.assertIn("no root", err)
        create_supervisor.assert_not_called()

    def test_ownership_failure_exits_3_and_restores_signal_handlers(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        fake = FakeSupervisor(start_error=SupervisorAlreadyRunning("held by pid 1"))
        code, _, err, _, _ = self.run_main(supervisor=fake)
        self.assertEqual(code, 3)
        self.assertIn("Supervisor ownership failed", err)
        self.assertEqual(fake.stopped, 0)
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_supervisor_that_stops_by_itself_exits_0(self):
        fake = FakeSupervisor(running_after_start=False)
        code, out, _, _, _ = self.run_main(supervisor=fake)
        self.assertEqual(code, 0)
        self.assertIn("Virtuoso supervisor started for /nonexistent/projects", out)
        self.assertEqual(fake.stopped, 0)

    def test_supervisor_stopped_after_error_exits_1(self):
        fake = FakeSupervisor(running_after_start=False, last_error=RuntimeError("boom"))
        code, _, err, _, _ = self.run_main(supervisor=fake)
        self.assertEqual(code, 1)
        self.assertIn("Supervisor stopped after error: boom", err)

    def test_sigterm_drains_and_exits_0(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        fake = FakeSupervisor(signal_on_start=signal.SIGTERM)
        code, _, _, _, _ = self.run_main(supervisor=fake)
        self.assertEqual(code, 0)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_sigint_with_drain_timeout_exits_4(self):
        fake = FakeSupervisor(signal_on_start=signal.SIGINT, stop_result=False)
        code, _, err, _, _ = self.run_main(supervisor=fake)
        self.assertEqual(code, 4)
        self.assertIn("Supervisor drain timed out", err)


if __name__ == "__main__":
    unittest.main()
