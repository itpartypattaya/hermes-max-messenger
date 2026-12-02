"""Requirements for the send journal of the sidecar (plan step 4; used by sending and the bridge).

What a user relies on:
- after a crash or `kill -9` the sidecar knows which sends may already have reached MAX: a send
  that started and has no outcome becomes `unknown` and is never repeated on its own; a bridge
  reply that was accepted but not started is reported as not sent, so the person can send it again;
- a write is on disk before the sidecar acts on it (fsync), and a write cut in the middle by a
  crash does not break reading or later writes;
- the journal never holds message texts: other people's words do not land on disk through it.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, sidecar_module

journal = sidecar_module("journal")


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "journal.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_last_state_of_a_send_survives_a_restart(self):
        j = journal.Journal(self.path)
        j.record("d1", "prepared", chat_id=7, source="tool")
        j.record("d1", "started", chat_id=7, source="tool")
        j.record("d1", "sent_verified", chat_id=7, max_message_id=555, source="tool")
        j.record("d2", "prepared", chat_id=8, source="tool")
        again = journal.Journal(self.path)
        first = again.last("d1")
        self.assertEqual(first["state"], "sent_verified")
        self.assertEqual(first["max_message_id"], 555)
        self.assertEqual(first["chat_id"], 7)
        self.assertEqual(again.last("d2")["state"], "prepared")
        self.assertIsNone(again.last("never-seen"))

    def test_a_record_is_flushed_to_disk_before_record_returns(self):
        j = journal.Journal(self.path)
        synced = []
        real_fsync = os.fsync
        with mock.patch.object(journal.os, "fsync", side_effect=lambda fd: (synced.append(fd), real_fsync(fd))):
            j.record("d1", "started", chat_id=7, source="tool")
        self.assertTrue(synced, "record() must fsync")
        self.assertIn('"started"', self.path.read_text(encoding="utf-8"))

    def test_after_a_crash_started_becomes_unknown_and_accepted_becomes_not_sent(self):
        j = journal.Journal(self.path)
        j.record("tool-send", "started", chat_id=7, source="tool")
        j.record("bridge-reply", "accepted", chat_id=9, tg_chat_id=-100, tg_message_id=31, source="bridge")
        j.record("draft", "prepared", chat_id=7, source="tool")
        j.record("done", "started", chat_id=7, source="tool")
        j.record("done", "sent_verified", chat_id=7, max_message_id=1, source="tool")
        j.record("half", "sent", chat_id=7, max_message_id=2, source="tool")

        changed = journal.Journal(self.path).recover()

        self.assertEqual(changed, {"tool-send": "unknown", "bridge-reply": "failed_before_send",
                                   "draft": "expired", "half": "sent_unverified"})
        after = journal.Journal(self.path)
        self.assertEqual(after.last("tool-send")["state"], "unknown")
        self.assertEqual(after.last("bridge-reply")["state"], "failed_before_send")
        self.assertEqual(after.last("bridge-reply")["reason"], "restart")
        self.assertEqual(after.last("bridge-reply")["tg_message_id"], 31,
                         "the bridge needs the Telegram ids to put ❌ on the right reply")
        self.assertEqual(after.last("done")["state"], "sent_verified")

    def test_recovery_is_idempotent(self):
        j = journal.Journal(self.path)
        j.record("d1", "started", chat_id=7, source="tool")
        self.assertEqual(journal.Journal(self.path).recover(), {"d1": "unknown"})
        self.assertEqual(journal.Journal(self.path).recover(), {})

    def test_a_write_cut_by_a_crash_breaks_neither_reading_nor_the_next_write(self):
        j = journal.Journal(self.path)
        j.record("a", "sent_verified", chat_id=7, max_message_id=1, source="tool")
        with open(self.path, "ab") as fh:
            fh.write(b'{"key": "b", "state": "sta')  # kill -9 in the middle of a line
        reopened = journal.Journal(self.path)
        self.assertEqual(reopened.last("a")["state"], "sent_verified")
        self.assertIsNone(reopened.last("b"))
        self.assertEqual(reopened.recover(), {})
        reopened.record("c", "started", chat_id=7, source="tool")
        final = journal.Journal(self.path)
        self.assertEqual(final.last("c")["state"], "started")
        self.assertEqual(final.last("a")["state"], "sent_verified")

    def test_an_empty_or_missing_file_is_an_empty_journal(self):
        self.assertIsNone(journal.Journal(self.path).last("x"))
        self.path.write_bytes(b"")
        self.assertEqual(journal.Journal(self.path).recover(), {})

    def test_message_texts_and_unknown_fields_never_reach_the_file(self):
        j = journal.Journal(self.path)
        for field in ("text", "name", "phone", "token", "title"):
            with self.assertRaises(ValueError, msg=field):
                j.record("d1", "prepared", chat_id=7, source="tool", **{field: "Секрет 123"})
        with self.assertRaises(ValueError):
            j.record("d1", "maybe_sent", chat_id=7, source="tool")
        content = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        self.assertNotIn("Секрет", content)
        self.assertNotIn("maybe_sent", content)

    @unittest.skipUnless(POSIX, "file modes are POSIX")
    def test_the_file_is_readable_by_the_owner_only(self):
        journal.Journal(self.path).record("d1", "prepared", chat_id=7, source="tool")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)



class DeleteStatesTest(unittest.TestCase):
    """0.8.0: a deletion cut by a restart is never taken for done, and may be tried again."""

    def test_a_deletion_left_without_an_outcome_is_unverified_after_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal.jsonl"
            first = journal.Journal(path)
            first.record("tg:1:2", "sent_verified", source="bridge", chat_id=5, max_message_id=9)
            first.record("tg:1:2", "deleting", source="bridge", chat_id=5, max_message_id=9)
            again = journal.Journal(path)
            self.assertEqual(again.recover(), {"tg:1:2": "delete_unverified"})
            last = again.last("tg:1:2")
            self.assertEqual((last["state"], last["max_message_id"]), ("delete_unverified", 9))


if __name__ == "__main__":
    unittest.main()
