import unittest

from virtuoso.core.events import EventDispatchError, EventDispatcher
from virtuoso.core.models import Event


class EventDispatcherTests(unittest.TestCase):
    def test_noncritical_failure_is_isolated(self):
        dispatcher = EventDispatcher()
        calls = []

        def broken(event):
            raise RuntimeError("broken")

        dispatcher.subscribe("demo", broken)
        dispatcher.subscribe("demo", lambda event: calls.append(event.name))
        with self.assertLogs("virtuoso.core.events", level="ERROR"):
            results = dispatcher.emit(Event("demo", "now", "project"))

        self.assertEqual(calls, ["demo"])
        self.assertEqual([result.success for result in results], [False, True])

    def test_critical_failure_is_explicit(self):
        dispatcher = EventDispatcher()
        dispatcher.subscribe(
            "demo", lambda event: 1 / 0, critical=True, name="critical"
        )
        with self.assertLogs("virtuoso.core.events", level="ERROR"):
            with self.assertRaises(EventDispatchError):
                dispatcher.emit(Event("demo", "now", "project"))


if __name__ == "__main__":
    unittest.main()
