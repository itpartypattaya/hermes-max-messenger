"""Requirements for what the sidecar does to its data dir at start (plan step 4).

What a user relies on: the session, the account record and the journal are the owner's only (PyMax
does not set modes itself), and the start never breaks anything else in the plugin data dir, above
all the sidecar venv, whose interpreter and scripts must stay executable.
"""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from _helpers import POSIX, sidecar_module


@unittest.skipUnless(POSIX, "file modes are POSIX; the sidecar runs on linux and macos")
class DataDirModesTest(unittest.TestCase):
    def setUp(self):
        self.main = sidecar_module("main")
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "plugin-data"
        (self.data / "session").mkdir(parents=True, mode=0o755)
        (self.data / "venv" / "bin").mkdir(parents=True)
        for name in ("session/session.db", "session/session.db-wal", "account.json", "journal.jsonl"):
            (self.data / name).write_text("x", encoding="utf-8")
            os.chmod(self.data / name, 0o644)
        self.script = self.data / "venv" / "bin" / "pip"
        self.script.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.script, 0o755)
        os.chmod(self.data, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_private_files_become_the_owners_only(self):
        self.main._tighten(self.data)
        self.assertEqual(self.mode(self.data), 0o700)
        self.assertEqual(self.mode(self.data / "session"), 0o700)
        for name in ("session/session.db", "session/session.db-wal", "account.json", "journal.jsonl"):
            self.assertEqual(self.mode(self.data / name), 0o600, name)

    def test_the_venv_stays_executable(self):
        self.main._tighten(self.data)
        self.assertEqual(self.mode(self.script), 0o755)


if __name__ == "__main__":
    unittest.main()
