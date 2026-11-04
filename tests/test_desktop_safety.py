"""Regression tests for desktop live test safety, data preservation, and owned process checks."""

import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.test_live_desktop_ubuntu import (
    SafeSmokeWorkspace,
    configure_environment,
    determine_port,
    find_free_port,
    is_port_in_use,
    resolve_python_executable,
    resolve_repo_root,
    verify_process_owns_port,
)


class TestDesktopLiveSafety(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.user_projects_dir = self.root / "real_user_projects"
        self.user_projects_dir.mkdir(parents=True, exist_ok=True)

        # Create a simulated pre-existing user project with important files
        self.valuable_project = self.user_projects_dir / "user_important_project"
        self.valuable_project.mkdir(parents=True, exist_ok=True)
        (self.valuable_project / "context.md").write_text("# Sensitive User Data\nDO NOT DELETE\n", encoding="utf-8")
        (self.valuable_project / "solution.py").write_text("print('Production code')\n", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_smoke_environment_isolation_preserves_user_data(self):
        """Verify that SafeSmokeWorkspace with isolate=True leaves user project root 100% untouched."""
        orig_files = list(self.user_projects_dir.rglob("*"))

        workspace = SafeSmokeWorkspace(
            seed_projects_root=self.user_projects_dir,
            isolate=True,
        )
        active_root, smoke_name = workspace.setup()

        # Active root must be inside an isolated temporary directory, NOT user_projects_dir
        self.assertNotEqual(active_root, self.user_projects_dir)
        self.assertTrue(str(active_root).startswith(tempfile.gettempdir()))

        # User projects root must NOT have any smoke directory created in it
        self.assertFalse((self.user_projects_dir / smoke_name).exists())
        self.assertFalse((self.user_projects_dir / ".virtuoso" / "projects" / smoke_name).exists())

        # Isolated workspace must contain the seeded project and smoke project
        self.assertTrue((active_root / "user_important_project").is_dir())
        self.assertTrue((active_root / smoke_name).is_dir())

        # Verify integrity assertions
        workspace.verify_seed_integrity()

        # Teardown / cleanup
        workspace.cleanup()

        # User projects root must be completely identical to before
        after_files = list(self.user_projects_dir.rglob("*"))
        self.assertEqual(orig_files, after_files)
        self.assertTrue((self.valuable_project / "context.md").is_file())
        self.assertEqual(
            (self.valuable_project / "context.md").read_text(encoding="utf-8"),
            "# Sensitive User Data\nDO NOT DELETE\n",
        )

    def test_preexisting_directory_collision_rejected_without_deletion(self):
        """In non-isolated mode, verify that an existing directory is never overwritten or deleted."""
        workspace = SafeSmokeWorkspace(
            seed_projects_root=self.user_projects_dir,
            isolate=False,
            custom_projects_root=self.user_projects_dir,
        )
        # Force colliding directory name
        colliding_name = workspace.smoke_project_name
        colliding_dir = self.user_projects_dir / colliding_name
        colliding_dir.mkdir(parents=True, exist_ok=True)
        secret_file = colliding_dir / "user_prior_work.txt"
        secret_file.write_text("Keep this safe", encoding="utf-8")

        with self.assertRaises(RuntimeError) as ctx:
            workspace.setup()

        self.assertIn("Refusing to overwrite pre-existing", str(ctx.exception))
        # Ensure the pre-existing file was NOT deleted
        self.assertTrue(secret_file.is_file())
        self.assertEqual(secret_file.read_text(encoding="utf-8"), "Keep this safe")

    def test_port_collision_detection_and_safe_selection(self):
        """Verify that port collisions raise errors on explicit ports and find alternatives for auto."""
        # Bind a socket to hold an active port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            occupied_port = s.getsockname()[1]
            s.listen(1)

            self.assertTrue(is_port_in_use("127.0.0.1", occupied_port))

            # Explicitly requesting the occupied port must raise RuntimeError
            with self.assertRaises(RuntimeError) as ctx:
                determine_port(requested_port=occupied_port, host="127.0.0.1")
            self.assertIn("already in use by an existing process", str(ctx.exception))

            # Auto-detect must return a free port distinct from occupied_port
            free_port = find_free_port("127.0.0.1")
            self.assertNotEqual(free_port, occupied_port)
            self.assertFalse(is_port_in_use("127.0.0.1", free_port))

    def test_owned_subprocess_verification(self):
        """Verify that verify_process_owns_port correctly matches PID to listening socket."""
        # Start a local Python listening socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(1)

        try:
            current_pid = os.getpid()
            # The current process owns this socket
            self.assertTrue(verify_process_owns_port(current_pid, "127.0.0.1", port))

            # An arbitrary dead/alien PID must NOT be verified as owner
            alien_pid = 999999
            self.assertFalse(verify_process_owns_port(alien_pid, "127.0.0.1", port))
            self.assertFalse(verify_process_owns_port(-1, "127.0.0.1", port))
        finally:
            sock.close()

    def test_cleanup_only_removes_created_paths_in_custom_root(self):
        """In non-isolated mode, only paths created in this specific run are cleaned up."""
        workspace = SafeSmokeWorkspace(
            seed_projects_root=self.user_projects_dir,
            isolate=False,
            custom_projects_root=self.user_projects_dir,
        )
        active_root, smoke_name = workspace.setup()
        smoke_dir = active_root / smoke_name
        self.assertTrue(smoke_dir.is_dir())

        # Pre-existing project must still be there
        self.assertTrue(self.valuable_project.is_dir())

        # Cleanup
        workspace.cleanup()

        # The created smoke directory is cleaned up
        self.assertFalse(smoke_dir.exists())
        # The valuable user project is completely preserved
        self.assertTrue(self.valuable_project.is_dir())
        self.assertTrue((self.valuable_project / "context.md").is_file())

    def test_parametric_config_helpers(self):
        """Verify configuration helpers handle environment variables and fallbacks gracefully."""
        # resolve_repo_root
        custom_root = self.root / "custom_repo"
        self.assertEqual(resolve_repo_root(custom_root), custom_root)

        # resolve_python_executable
        py_bin = resolve_python_executable()
        self.assertTrue(Path(py_bin).is_file() or py_bin.startswith("python"))

        # configure_environment offscreen
        configure_environment(self.root, offscreen=True)
        self.assertEqual(os.environ.get("QT_QPA_PLATFORM"), "offscreen")


if __name__ == "__main__":
    unittest.main()
