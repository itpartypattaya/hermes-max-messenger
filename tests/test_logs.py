"""Requirement: the diagnostic logs in the plugin data dir do not grow for ever. Past `files.LOG_LIMIT` a log
becomes `<name>.1` (the one before it goes) and a new one begins, so the last events are always there and each log
takes twice the limit at most. The send journal is not a log and is never cut (`test_sidecar_journal.py`).
"""
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, plugin_module
from test_cli import run_cli, write_setup

files = plugin_module("cli").files
probe = plugin_module("probe")


class LogSizeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def fill(self, name, size, mark=b"old"):
        (self.dir / name).write_bytes(mark + b"." * (size - len(mark) - 1) + b"\n")

    def test_a_full_probe_log_is_put_aside_and_the_new_event_is_kept(self):
        self.fill("probe.log", files.LOG_LIMIT + 1)
        self.fill("probe.log.1", 10, mark=b"older")
        log = probe.make_logger(lambda: self.dir)
        log("first")
        log("second")
        self.assertTrue((self.dir / "probe.log.1").read_bytes().startswith(b"old."))
        lines = (self.dir / "probe.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([('"first"' in line, '"second"' in line) for line in lines], [(True, False), (False, True)])
        if POSIX:
            self.assertEqual((self.dir / "probe.log").stat().st_mode & 0o777, 0o600)

    def test_a_probe_log_within_the_limit_goes_on(self):
        self.fill("probe.log", 100)
        probe.make_logger(lambda: self.dir)("first")
        self.assertFalse((self.dir / "probe.log.1").exists())
        self.assertTrue((self.dir / "probe.log").read_bytes().startswith(b"old."))

    def test_start_puts_a_full_sidecar_log_aside(self):
        write_setup(self.dir, sys.executable)
        self.fill("sidecar.log", files.LOG_LIMIT + 1)

        def started(argv, stdout, **kwargs):
            os.write(stdout, b"new sidecar")
            return types.SimpleNamespace(poll=lambda: 3)
        with mock.patch.object(subprocess, "Popen", started):
            run_cli(["start"], self.dir)
        self.assertEqual((self.dir / "sidecar.log").read_bytes(), b"new sidecar")
        self.assertTrue((self.dir / "sidecar.log.1").read_bytes().startswith(b"old."))


if __name__ == "__main__":
    unittest.main()
