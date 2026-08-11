import os
import sys
import unittest

from virtuoso.storage.process_identity import (
    ProcessMatch,
    compare_process_identity,
    get_process_identity,
)


class ProcessIdentityTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc contract")
    def test_linux_identity_matches_current_process(self):
        identity = get_process_identity(os.getpid())
        self.assertIsNotNone(identity)
        self.assertTrue(identity.supported)
        self.assertTrue(identity.start_token)
        self.assertEqual(
            compare_process_identity(os.getpid(), identity.start_token),
            ProcessMatch.SAME,
        )

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc contract")
    def test_linux_identity_detects_pid_reuse_token_mismatch(self):
        self.assertEqual(
            compare_process_identity(os.getpid(), "definitely-not-this-process"),
            ProcessMatch.MISMATCH,
        )

    def test_dead_pid_is_reported_as_dead(self):
        self.assertEqual(
            compare_process_identity(99999999, "unknown"), ProcessMatch.DEAD
        )


if __name__ == "__main__":
    unittest.main()
