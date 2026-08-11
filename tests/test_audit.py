import json
import tempfile
import threading
import unittest
from pathlib import Path

from virtuoso.core.models import Event
from virtuoso.storage.audit import AuditLogger, MalformedAuditLog, read_audit_log


class AuditTests(unittest.TestCase):
    def test_legacy_records_are_read_without_rewrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log.jsonl"
            original = '{"timestamp":"then","event":"PROJECT_INIT"}\n'
            path.write_text(original, encoding="utf-8")

            records = read_audit_log(path, project="legacy")

            self.assertEqual(records[0]["schema_version"], 0)
            self.assertEqual(records[0]["project"], "legacy")
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_normalized_failure_event_is_appended(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log.jsonl"
            logger = AuditLogger(path, "demo")
            event = Event(
                "task.failed",
                "now",
                "demo",
                task_id="task-1",
                agent="fake",
                payload={"error_type": "boom"},
            )
            logger(event)
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["schema_version"], 1)
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["event_id"], event.event_id)

    def test_concurrent_appends_remain_valid_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log.jsonl"
            logger = AuditLogger(path, "demo")
            threads = [
                threading.Thread(
                    target=logger,
                    args=(Event("task.started", str(index), "demo"),),
                )
                for index in range(10)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(len(read_audit_log(path)), 10)

    def test_malformed_record_has_explicit_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log.jsonl"
            path.write_text("{broken\n", encoding="utf-8")
            with self.assertRaisesRegex(MalformedAuditLog, ":1"):
                read_audit_log(path)


if __name__ == "__main__":
    unittest.main()
