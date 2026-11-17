"""The one reader for files an agent can write (virtuoso/storage/untrusted.py)."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from virtuoso.storage import untrusted
from virtuoso.storage.untrusted import (
    UNTRUSTED_HARDLINK,
    UNTRUSTED_INVALID_PATH,
    UNTRUSTED_LINK,
    UNTRUSTED_MISSING,
    UNTRUSTED_NOT_REGULAR,
    UNTRUSTED_OWNER,
    UNTRUSTED_REPLACED,
    UNTRUSTED_TOO_LARGE,
    UntrustedFileError,
    read_untrusted,
    read_untrusted_prefix,
)


class UntrustedReaderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "worktree"
        (self.root / "dir").mkdir(parents=True)
        self.secret = self.base / "operator-secret"
        self.secret.write_text("TOP-SECRET\n", encoding="utf-8")

    def assertCode(self, code, relative, **options):
        options.setdefault("max_bytes", 1024)
        with self.assertRaises(UntrustedFileError) as caught:
            read_untrusted(self.root, relative, **options)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code, "the error names no path or content")

    def test_regular_nested_file_is_read(self):
        (self.root / "dir" / "a.txt").write_bytes(b"content")
        self.assertEqual(read_untrusted(self.root, "dir/a.txt", max_bytes=7), b"content")

    def test_symlinked_last_component_is_refused(self):
        (self.root / "link").symlink_to(self.secret)
        self.assertCode(UNTRUSTED_LINK, "link")
        (self.root / "dangling").symlink_to(self.base / "nowhere")
        self.assertCode(UNTRUSTED_LINK, "dangling")

    def test_symlinked_directory_is_never_crossed(self):
        (self.root / "out").symlink_to(self.base)
        self.assertCode(UNTRUSTED_LINK, "out/operator-secret")

    def test_escaping_or_absolute_paths_are_refused(self):
        for relative in ("../operator-secret", "/etc/passwd", "dir/../x", "", "."):
            self.assertCode(UNTRUSTED_INVALID_PATH, relative)

    def test_missing_file(self):
        self.assertCode(UNTRUSTED_MISSING, "dir/absent")

    def test_fifo_and_directory_are_refused_without_blocking(self):
        os.mkfifo(self.root / "fifo")
        outcome = {}

        def read():
            try:
                read_untrusted(self.root, "fifo", max_bytes=10)
            except UntrustedFileError as error:
                outcome["code"] = error.code

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "reading a FIFO blocked")
        self.assertEqual(outcome.get("code"), UNTRUSTED_NOT_REGULAR)
        self.assertCode(UNTRUSTED_NOT_REGULAR, "dir")

    def test_size_limit_counts_bytes_read(self):
        (self.root / "f").write_bytes(b"x" * 10)
        self.assertEqual(len(read_untrusted(self.root, "f", max_bytes=10)), 10)
        self.assertCode(UNTRUSTED_TOO_LARGE, "f", max_bytes=9)
        self.assertEqual(len(read_untrusted_prefix(self.root, "f", max_bytes=4)), 5)

    def test_hardlink_and_owner_checks_are_opt_in(self):
        (self.root / "f").write_bytes(b"x")
        os.link(self.root / "f", self.root / "g")
        self.assertEqual(read_untrusted(self.root, "f", max_bytes=1), b"x")
        self.assertCode(UNTRUSTED_HARDLINK, "f", single_link=True)
        (self.root / "h").write_bytes(b"x")
        self.assertCode(UNTRUSTED_OWNER, "h", expected_uid=os.geteuid() + 1)
        self.assertEqual(read_untrusted(self.root, "h", max_bytes=1, expected_uid=os.geteuid()), b"x")

    def test_file_swapped_after_the_check_is_refused(self):
        (self.root / "f").write_bytes(b"checked")
        (self.root / "other").write_bytes(b"swapped-in")
        real_open = os.open

        def swapping_open(path, flags, *args, **kwargs):
            if path == "f" and kwargs.get("dir_fd") is not None and not flags & os.O_DIRECTORY:
                os.replace(self.root / "other", self.root / "f")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(untrusted.os, "open", side_effect=swapping_open):
            self.assertCode(UNTRUSTED_REPLACED, "f")

    def test_link_swapped_in_after_the_check_is_never_followed(self):
        (self.root / "f").write_bytes(b"checked")
        real_open = os.open

        def swapping_open(path, flags, *args, **kwargs):
            if path == "f" and kwargs.get("dir_fd") is not None and not flags & os.O_DIRECTORY:
                (self.root / "f").unlink()
                (self.root / "f").symlink_to(self.secret)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(untrusted.os, "open", side_effect=swapping_open):
            self.assertCode(UNTRUSTED_LINK, "f")


if __name__ == "__main__":
    unittest.main()
