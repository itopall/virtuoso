import tempfile
import unittest
from pathlib import Path

from virtuoso.configuration import ConfigurationError, Settings


class ConfigurationTests(unittest.TestCase):
    def test_web_defaults_to_loopback(self):
        settings = Settings.from_environment({})
        self.assertEqual(settings.web_host, "127.0.0.1")
        self.assertFalse(settings.allow_external_web)

    def test_external_bind_requires_explicit_opt_in(self):
        with self.assertRaises(ConfigurationError):
            Settings.from_environment({"VIRTUOSO_WEB_HOST": "0.0.0.0"})
        settings = Settings.from_environment(
            {
                "VIRTUOSO_WEB_HOST": "0.0.0.0",
                "VIRTUOSO_ALLOW_EXTERNAL_WEB": "true",
            }
        )
        self.assertEqual(settings.web_host, "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
