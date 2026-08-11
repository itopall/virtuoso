import tempfile
import threading
import time
import unittest
from pathlib import Path

from virtuoso.storage.lease import LeaseOwnershipError, SupervisorLease
from virtuoso.storage.filesystem import atomic_write_json


class SupervisorLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / ".virtuoso" / "supervisor.lease"

    def tearDown(self):
        self.temporary.cleanup()

    def lease(self, owner, timeout=1):
        return SupervisorLease(self.path, owner_id=owner, timeout_seconds=timeout)

    def test_acquire_renew_release_and_live_lease(self):
        first = self.lease("first")
        acquired = first.try_acquire()
        self.assertTrue(acquired.acquired)
        self.assertFalse(acquired.takeover)
        initial_expiry = acquired.record.lease_expires_at

        blocked = self.lease("second").try_acquire()
        self.assertFalse(blocked.acquired)
        self.assertEqual(blocked.record.owner_id, "first")

        time.sleep(0.01)
        renewed = first.renew()
        self.assertGreater(renewed.lease_expires_at, initial_expiry)
        first.release()
        self.assertFalse(self.path.exists())

    def test_token_mismatch_prevents_renew_and_release(self):
        lease = self.lease("owner")
        record = lease.try_acquire().record.to_dict()
        record["token"] = "someone-else"
        atomic_write_json(self.path, record)
        with self.assertRaises(LeaseOwnershipError):
            lease.renew()

        self.path.unlink()
        release_lease = self.lease("release-owner")
        release_record = release_lease.try_acquire().record.to_dict()
        release_record["token"] = "someone-else"
        atomic_write_json(self.path, release_record)
        with self.assertRaises(LeaseOwnershipError):
            release_lease.release()

    def test_expired_lease_is_taken_over(self):
        first = self.lease("first", timeout=0.03)
        first.try_acquire()
        time.sleep(0.05)
        second = self.lease("second", timeout=1)
        acquired = second.try_acquire()
        self.assertTrue(acquired.acquired)
        self.assertTrue(acquired.takeover)
        self.assertEqual(second.inspect().owner_id, "second")

    def test_simultaneous_takeover_has_single_winner(self):
        original = self.lease("expired", timeout=0.02)
        original.try_acquire()
        time.sleep(0.04)
        candidates = [self.lease("one"), self.lease("two")]
        barrier = threading.Barrier(2)
        results = []

        def acquire(candidate):
            barrier.wait()
            results.append(candidate.try_acquire())

        threads = [
            threading.Thread(target=acquire, args=(candidate,))
            for candidate in candidates
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)

        self.assertEqual(sum(result.acquired for result in results), 1)
        self.assertEqual(len(results), 2)


if __name__ == "__main__":
    unittest.main()
