import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from virtuoso.storage.locking import FileLock, LockTimeoutError


class LockingTests(unittest.TestCase):
    def test_acquire_records_owner_and_release_removes_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.lock"
            lock = FileLock(path, owner="test")
            lock.acquire()
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["owner"], "test")
            self.assertEqual(payload["pid"], os.getpid())
            lock.release()
            self.assertFalse(path.exists())

    def test_live_lock_collision_times_out(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.lock"
            with FileLock(path, owner="first"):
                with self.assertRaises(LockTimeoutError):
                    FileLock(
                        path,
                        owner="second",
                        timeout_seconds=0.02,
                        poll_seconds=0.005,
                    ).acquire()

    def test_dead_stale_lock_is_recovered(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.lock"
            stale = {
                "owner": "dead",
                "pid": 99999999,
                "timestamp": (
                    datetime.now(timezone.utc) - timedelta(hours=2)
                ).isoformat(),
                "token": "old",
            }
            path.write_text(json.dumps(stale), encoding="utf-8")

            with FileLock(
                path,
                owner="replacement",
                timeout_seconds=0.1,
                stale_after_seconds=1,
            ):
                payload = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(payload["owner"], "replacement")


if __name__ == "__main__":
    unittest.main()
