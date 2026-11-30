"""Requirement: no phone number, token, URL or message text in the sidecar log, the journal or the
answers of the send path, also when MAX or PyMax fails with such strings in the error
(plan steps 7 and 9; the bridge part comes with step 9).
"""
import asyncio
import io
import json
import logging
import tempfile
import unittest
from pathlib import Path

from _fake_max import SECRETS, FakeConnection, FakeMax
from _helpers import sidecar_module

send = sidecar_module("send")
journal_mod = sidecar_module("journal")
log = sidecar_module("log")

TEXT = "Позвони мне +79991234567, ссылка https://x.example/?t=SECRET-TOKEN"


class SendRedactionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stream = io.StringIO()
        log.configure(self.stream)

    def tearDown(self):
        log.reset()
        self.tmp.cleanup()

    def test_a_failing_send_leaves_no_secret_anywhere(self):
        path = Path(self.tmp.name) / "journal.jsonl"
        answers = []
        for error in (ConnectionError(f"lost while sending {TEXT}"), RuntimeError("join/abc SECRET-TOKEN")):
            fake = FakeMax()
            fake.send_error = error
            sender = send.Sender(FakeConnection(fake), journal_mod.Journal(path))

            async def go():
                prepared = await sender.prepare({"session_key": "s1", "chat_id": 11, "text": TEXT, "reply_to": 77})
                answers.append({k: v for k, v in prepared.items() if k != "reply_to"})
                answers.append(await sender.send({"session_key": "s1", "draft_id": prepared["draft_id"]}))
                answers.append(await sender.outcome({"draft_id": prepared["draft_id"]}))

            asyncio.run(go())
        logging.getLogger("pymax.app").warning("ping loop failed: %s", TEXT)  # a library record
        written = {"log": self.stream.getvalue(), "journal": path.read_text(encoding="utf-8"),
                   "answers": json.dumps(answers, ensure_ascii=False)}
        self.assertIn("unknown", written["answers"])
        for where, text in written.items():
            for secret in SECRETS + ("Позвони",):
                self.assertNotIn(secret, text, where)


if __name__ == "__main__":
    unittest.main()
