"""The env_guards contract: skip locally, fail when VIRTUOSO_REQUIRE_* is set."""

import os
import unittest
from unittest import mock

import env_guards


MISSING = (False, "dep is not installed")
PRESENT = (True, "")


class EnvGuardTests(unittest.TestCase):
    def _env(self, **values):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("VIRTUOSO_REQUIRE_")}
        clean.update(values)
        return mock.patch.dict(os.environ, clean, clear=True)

    def test_bwrap_missing_skips_without_require(self):
        with self._env():
            with self.assertRaises(unittest.SkipTest) as caught:
                env_guards.bwrap_missing("bwrap required for X")
        self.assertIn("VIRTUOSO_REQUIRE_BWRAP=1", str(caught.exception))

    def test_bwrap_missing_fails_with_require(self):
        with self._env(VIRTUOSO_REQUIRE_BWRAP="1"):
            with self.assertRaises(env_guards.RequiredDependencyMissing):
                env_guards.bwrap_missing("bwrap required for X")

    def test_required_dependency_missing_is_a_failure_not_a_skip(self):
        self.assertTrue(issubclass(env_guards.RequiredDependencyMissing, AssertionError))
        self.assertFalse(issubclass(env_guards.RequiredDependencyMissing, unittest.SkipTest))

    def test_require_bwrap_statement_and_decorator(self):
        with mock.patch.object(env_guards, "bwrap_status", return_value=MISSING):
            with self._env():
                with self.assertRaises(unittest.SkipTest):
                    env_guards.require_bwrap()
                decorated = env_guards.require_bwrap(lambda: None)
                self.assertTrue(getattr(decorated, "__unittest_skip__", False))
            with self._env(VIRTUOSO_REQUIRE_BWRAP="1"):
                with self.assertRaises(env_guards.RequiredDependencyMissing):
                    env_guards.require_bwrap()
        with mock.patch.object(env_guards, "bwrap_status", return_value=PRESENT):
            with self._env():
                self.assertIsNone(env_guards.require_bwrap())
                marker = object()
                self.assertIs(env_guards.require_bwrap(marker), marker)

    def test_require_pyside6_module(self):
        with mock.patch.object(env_guards, "pyside6_status", return_value=MISSING):
            with self._env():
                with self.assertRaises(unittest.SkipTest):
                    env_guards.require_pyside6_module()
            with self._env(VIRTUOSO_REQUIRE_PYSIDE6="1"):
                with self.assertRaises(env_guards.RequiredDependencyMissing):
                    env_guards.require_pyside6_module()
        with mock.patch.object(env_guards, "pyside6_status", return_value=PRESENT):
            with self._env(VIRTUOSO_REQUIRE_PYSIDE6="1"):
                self.assertIsNone(env_guards.require_pyside6_module())

    def test_only_exact_one_enables_require(self):
        for value in ("", "0", "true", "yes"):
            with self._env(VIRTUOSO_REQUIRE_BWRAP=value):
                with self.assertRaises(unittest.SkipTest):
                    env_guards.bwrap_missing("x")


if __name__ == "__main__":
    unittest.main()
