import subprocess
import unittest
from pathlib import Path


class StartSystemTests(unittest.TestCase):
    def test_launcher_has_valid_bash_syntax_and_independent_children(self):
        repository = Path(__file__).resolve().parents[1]
        launcher = repository / "start_system.sh"

        result = subprocess.run(
            ["bash", "-n", str(launcher)],
            cwd=repository,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        source = launcher.read_text(encoding="utf-8")
        self.assertIn("python3 -m virtuoso.supervisor", source)
        self.assertIn("TELEGRAM_BOT_TOKEN", source)
        self.assertIn("wait -n -p", source)


if __name__ == "__main__":
    unittest.main()
