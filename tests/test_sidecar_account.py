"""Requirements for signing in and out (`sidecar/account.py`, run by `login` / `logout`) (plan step 5).

What a user relies on:
- signing in never happens beside a running sidecar (two clients on one session file) and never
  replaces an existing session without `logout` first;
- after signing in, the account is recorded: the sidecar later refuses a session of another account;
- `logout` removes the session from this machine even when MAX cannot be reached, and says whether
  MAX itself confirmed the end of the session (if not, the person ends it on the phone).

The QR sign-in and the server logout are PyMax calls; here they are replaced by fakes.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from _helpers import POSIX, sidecar_module


@unittest.skipUnless(POSIX, "flock and file modes are POSIX")
class AccountTest(unittest.TestCase):
    def setUp(self):
        self.account = sidecar_module("account")
        self.lifecycle = sidecar_module("lifecycle")
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "plugin-data"
        self.data.mkdir(mode=0o700)
        self.qr_calls = []
        self.logout_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    async def fake_qr(self, session_dir):
        self.qr_calls.append(session_dir)
        (session_dir / "session.db").write_bytes(b"new session")
        return 4242

    def make_logout(self, *, outcome):
        async def server_logout(session_dir):
            self.logout_calls.append(session_dir)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return server_logout

    def login(self):
        return asyncio.run(self.account.login(self.data, qr_login=self.fake_qr))

    def logout(self, outcome=True):
        return asyncio.run(self.account.logout(self.data, server_logout=self.make_logout(outcome=outcome)))

    def test_login_records_the_account_for_the_owner_only(self):
        self.assertEqual(self.login(), "signed_in")
        record = json.loads((self.data / "account.json").read_text(encoding="utf-8"))
        self.assertEqual(record["account_id"], 4242)
        self.assertEqual((self.data / "account.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.data / "session").stat().st_mode & 0o777, 0o700)

    def test_login_never_replaces_an_existing_session(self):
        (self.data / "session").mkdir()
        (self.data / "session" / "session.db").write_bytes(b"old session")
        self.assertEqual(self.login(), "session_exists")
        self.assertEqual(self.qr_calls, [])
        self.assertEqual((self.data / "session" / "session.db").read_bytes(), b"old session")

    def test_login_and_logout_refuse_while_the_sidecar_holds_the_lock(self):
        (self.data / "session").mkdir()
        (self.data / "session" / "session.db").write_bytes(b"live session")
        with self.lifecycle.hold_lock(self.data):
            self.assertEqual(self.login(), "sidecar_running")
            self.assertEqual(self.logout(), "sidecar_running")
        self.assertEqual(self.qr_calls, [])
        self.assertEqual(self.logout_calls, [])
        self.assertTrue((self.data / "session" / "session.db").exists())

    def test_a_failed_qr_sign_in_records_no_account(self):
        async def failing_qr(session_dir):
            (session_dir / "session.db").write_bytes(b"half-made session")  # PyMax opens it early
            raise TimeoutError("nobody scanned the code")
        with self.assertRaises(TimeoutError):
            asyncio.run(self.account.login(self.data, qr_login=failing_qr))
        self.assertFalse((self.data / "account.json").exists())
        self.assertEqual(list((self.data / "session").iterdir()), [],
                         "a failed attempt leaves nothing that blocks the next login")

    def test_logout_ends_the_session_on_the_server_and_here(self):
        self.login()
        self.assertEqual(self.logout(outcome=True), "logged_out")
        self.assertEqual(len(self.logout_calls), 1)
        self.assertFalse((self.data / "account.json").exists())
        self.assertEqual(list((self.data / "session").iterdir()), [])

    def test_logout_removes_the_local_session_even_when_max_is_unreachable(self):
        self.login()
        (self.data / "session" / "session.db-wal").write_bytes(b"wal")
        self.assertEqual(self.logout(outcome=ConnectionError("no network")), "removed_locally")
        self.assertFalse((self.data / "account.json").exists())
        self.assertEqual(list((self.data / "session").iterdir()), [])

    def test_logout_without_a_session_is_harmless(self):
        self.assertEqual(self.logout(), "no_session")
        self.assertEqual(self.logout_calls, [])


if __name__ == "__main__":
    unittest.main()
