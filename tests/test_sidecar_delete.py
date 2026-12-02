"""Requirements for `!удалить` in a topic of the bridge, sidecar side (0.8.0).

What a person relies on ("I answered the wrong person / with a typo — take it back without opening MAX"):
- `!удалить` as a reply to her own message of the topic, one that went to MAX from there, deletes that very
  MAX message for everyone (MAX is asked with exactly its id, once), and the topic says how it ended;
- "deleted" is said only when reading the message back shows it gone; when MAX still has it, the topic says
  it was not confirmed, and a later `!удалить` may try again;
- nothing is deleted for a message that did not go to MAX from this topic (a message of the other person, a
  post of the bot, a send that failed or whose outcome is unknown), for a message MAX says is not hers, or for
  one older than 48 hours: the topic says why;
- the same command delivered twice deletes once; a deletion cut by a restart is never taken for done;
- the journal keeps states and ids only.
"""
import asyncio
import unittest

from _fake_max import FakeConnection
from test_sidecar_dm import TG_DM, DmCase, DmMax, DmTelegram, bridge_mod, dm_settings, journal_mod, links_mod
from test_sidecar_bridge import DM, PEER, T0, msg

CMD = 8100
HOUR = 3600


class DeleteMax(DmMax):
    """MAX that deletes: a deleted message reads back with `status: REMOVED`, as PyMax 2.5.0 marks it."""

    def __init__(self):
        super().__init__()
        self.deleted = []           # (chat_id, message_id) as asked
        self.ignore_delete = False  # MAX answers, but the message stays
        self.delete_error = None
        self.error_after = False    # the error comes after MAX deleted it (a lost answer)
        self.vanish = False         # a deleted message reads back as nothing, not as REMOVED
        self.read_delay = 0.0       # real seconds a read takes (a slow MAX)

    async def get_message(self, chat_id, message_id):
        await asyncio.sleep(self.read_delay)
        return await super().get_message(chat_id, message_id)

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete_message", chat_id))
        self.deleted.append((chat_id, message_id))
        if self.delete_error is not None and not self.error_after:
            raise self.delete_error
        if not self.ignore_delete and (chat_id, message_id) in self.store:
            if self.vanish:
                del self.store[(chat_id, message_id)]
            else:
                self.store[(chat_id, message_id)] = {**self.store[(chat_id, message_id)], "status": "REMOVED"}
        if self.delete_error is not None:
            raise self.delete_error


class DeleteCase(DmCase):
    def setUp(self):
        super().setUp()
        self.loop.run_until_complete(self.bridge.close())
        self.max = DeleteMax()
        self.bridge = self.make_bridge()
        self.configure()
        self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1))

    def make_bridge(self, notices=()):
        self.conn = FakeConnection(self.max)
        return bridge_mod.Bridge(
            self.conn, links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"), notices=list(notices),
            telegram_factory=lambda token: DmTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch)

    def sent_id(self, message_id=7900):
        """The MAX id of what the person's message became."""
        return self.journal_last(message_id)["max_message_id"]

    def journal_last(self, message_id):
        key = f"tg:{TG_DM}:{message_id}"
        return [r for r in self.journal() if r["key"] == key][-1]

    def delete(self, reply_to=7900, command_id=CMD, thread="topic"):
        answer = self.go(self.bridge.command({"tg_chat_id": TG_DM, "tg_message_id": command_id, "reply_to": reply_to,
                                              "command": "delete", "block": False,
                                              "thread_id": self.thread(DM) if thread == "topic" else thread}))
        self.go(self.bridge.idle())
        return answer

    def said_on(self, command_id=CMD):
        return [p["text"] for p in self.answers(command_id)]


class DeleteTest(DeleteCase):
    def test_her_own_message_is_deleted_in_max_and_the_topic_says_so(self):
        self.say("Опечатка")
        mid = self.sent_id()
        self.assertEqual(self.delete()["status"], "accepted")
        self.assertEqual(self.max.deleted, [(DM, mid)])
        said = self.said_on()
        self.assertEqual(len(said), 1)
        self.assertIn("Удалено", said[0])
        self.assertEqual(self.answers(CMD)[0]["thread_id"], self.thread(DM))
        self.assertEqual(self.journal_last(7900)["state"], "deleted")

    def test_a_message_max_still_has_is_not_called_deleted_and_may_be_tried_again(self):
        self.say("Опечатка")
        self.max.ignore_delete = True
        self.delete()
        self.assertNotIn("Удалено", self.said_on()[0])
        self.assertIn("не подтвердил", self.said_on()[0])
        self.assertEqual(self.journal_last(7900)["state"], "delete_unverified")
        self.max.ignore_delete = False
        self.delete(command_id=CMD + 1)
        self.assertIn("Удалено", self.said_on(CMD + 1)[0])
        self.assertEqual(len(self.max.deleted), 2)

    def test_an_error_of_max_is_checked_by_reading_back_not_guessed(self):
        self.say("Опечатка")
        self.max.delete_error = RuntimeError("socket closed")
        self.delete()
        self.assertEqual(self.journal_last(7900)["state"], "delete_unverified")
        self.assertNotIn("Удалено", self.said_on()[0])

    def test_the_same_command_twice_deletes_once(self):
        self.say("Опечатка")
        self.delete()
        self.assertEqual(self.delete()["status"], "duplicate")
        self.assertEqual(len(self.max.deleted), 1)
        self.assertEqual(len(self.said_on()), 1)

    def test_a_message_already_gone_is_not_deleted_again(self):
        self.say("Опечатка")
        key = (DM, self.sent_id())
        self.max.store[key] = {**self.max.store[key], "status": "REMOVED"}
        self.delete()
        self.assertEqual(self.max.deleted, [])
        self.assertIn("уже нет", self.said_on()[0])


class RefusalTest(DeleteCase):
    def assert_refused(self, words, command_id=CMD):
        said = self.said_on(command_id)
        self.assertEqual(self.max.deleted, [])
        self.assertEqual(len(said), 1, said)
        self.assertIn(words, said[0])
        self.assertNotIn("Удалено", said[0])

    def test_a_message_that_did_not_go_from_this_topic_is_not_deleted(self):
        post = self.wire.posts[-1]["message_id"]  # the bridge post of the other person's message
        self.delete(reply_to=post)
        self.assert_refused("ваше собственное")

    def test_a_send_that_failed_or_is_unknown_is_not_deleted(self):
        self.say("Файл", message_id=7901, file={"kind": "document", "file_id": "missing", "size": 10})
        self.delete(reply_to=7901)
        self.assert_refused("не ушло")

    def test_a_message_still_being_sent_is_not_deleted(self):
        self.say("Опечатка")
        mid, thread = self.sent_id(), self.thread(DM)
        self.go(self.bridge.close())
        # the journal on disk in the middle of a send: MAX gave an id, the check has not ended yet
        journal_mod.Journal(self.dir / "journal.jsonl").record(
            f"tg:{TG_DM}:7950", "sent", source="bridge", chat_id=DM, max_message_id=mid, tg_chat_id=TG_DM,
            tg_message_id=7950, thread_id=thread)
        self.bridge = self.make_bridge()
        self.configure()
        self.delete(reply_to=7950)
        self.assert_refused("отправляется")  # review: the truth is "still being sent", not "did not go"

    def test_a_message_max_says_is_not_hers_is_not_deleted(self):
        self.say("Опечатка")
        key = (DM, self.sent_id())
        self.max.store[key] = {**self.max.store[key], "sender": PEER}
        self.delete()
        self.assert_refused("ваше собственное")

    def test_a_message_older_than_two_days_is_not_deleted(self):
        self.say("Опечатка")
        self.clock.t += 49 * HOUR
        self.delete()
        self.assert_refused("48 часов")

    def test_a_command_from_another_topic_is_not_taken_for_this_one(self):
        self.say("Опечатка")
        self.delete(thread=self.thread(DM) + 50)
        self.assert_refused("ваше собственное")

    def test_max_away_deletes_nothing_and_says_so(self):
        self.say("Опечатка")
        self.conn.state = "reconnecting"
        self.delete()
        self.assertEqual(self.max.deleted, [])
        self.assertIn("Не удалено", self.said_on()[0])

    def test_the_journal_holds_no_text(self):
        self.say("Секретный текст ответа")
        self.delete()
        raw = (self.dir / "journal.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Секретный", raw)



class ReviewTest(DeleteCase):
    """Requirements found by the reviews of 0.8.0 (Codex, Fable 5.2)."""

    def record_on_disk(self, message_id, state, mid, thread):
        self.go(self.bridge.close())
        journal_mod.Journal(self.dir / "journal.jsonl").record(
            f"tg:{TG_DM}:{message_id}", state, source="bridge", chat_id=DM, max_message_id=mid, tg_chat_id=TG_DM,
            tg_message_id=message_id, thread_id=thread)

    def test_a_deletion_cut_by_a_restart_says_not_confirmed_not_not_sent(self):
        self.say("Опечатка")
        self.record_on_disk(7900, "deleting", self.sent_id(), self.thread(DM))
        self.bridge = self.make_bridge()  # without the restart's notices: they come below
        self.go(self.bridge.close())
        self.restart()
        self.configure()
        said = [p["text"] for p in self.answers(7900)]
        self.assertTrue(any("не подтвердил" in t for t in said), said)
        self.assertFalse(any("Не отправлено" in t for t in said), said)

    def test_a_message_max_does_not_return_before_the_delete_is_not_called_deleted(self):
        self.say("Опечатка")
        key = (DM, self.sent_id())
        kept = self.max.store.pop(key)
        self.delete()
        self.assertEqual(self.max.deleted, [])
        self.assertNotIn("уже нет", self.said_on()[0])
        self.assertIn("не нашёл", self.said_on()[0])
        self.max.store[key] = kept
        self.delete(command_id=CMD + 1)
        self.assertIn("Удалено", self.said_on(CMD + 1)[0], "nothing was written that stops a later !удалить")

    def test_a_message_that_reads_back_as_nothing_after_the_delete_is_not_confirmed(self):
        self.say("Опечатка")
        self.max.vanish = True
        self.delete()
        self.assertEqual(self.journal_last(7900)["state"], "delete_unverified")
        self.assertNotIn("Удалено", self.said_on()[0])

    def test_a_lost_answer_after_the_delete_is_settled_by_reading_back(self):
        self.say("Опечатка")
        self.max.delete_error, self.max.error_after = RuntimeError("answer lost"), True
        self.delete()
        self.assertIn("Удалено", self.said_on()[0])
        self.assertEqual(self.journal_last(7900)["state"], "deleted")

    def test_a_send_that_did_not_read_back_the_same_is_not_deleted(self):
        self.say("Опечатка")
        self.record_on_disk(7951, "sent_unverified", self.sent_id(), self.thread(DM))
        self.bridge = self.make_bridge()
        self.configure()
        self.delete(reply_to=7951)
        self.assertEqual(self.max.deleted, [])
        self.assertIn("не подтвердилась", self.said_on()[0])

    def test_two_commands_on_one_message_delete_once(self):
        self.say("Опечатка")
        self.max.ignore_delete = True  # an uncertain first outcome must not let the second one delete again
        self.max.read_delay = 0.05     # the second command comes while the first one still reads MAX
        first = self.go(self.bridge.command({"tg_chat_id": TG_DM, "tg_message_id": CMD, "reply_to": 7900,
                                             "command": "delete", "block": False, "thread_id": self.thread(DM)}))
        second = self.go(self.bridge.command({"tg_chat_id": TG_DM, "tg_message_id": CMD + 1, "reply_to": 7900,
                                              "command": "delete", "block": False, "thread_id": self.thread(DM)}))
        self.go(self.bridge.idle())
        self.assertEqual((first["status"], second["status"]), ("accepted", "delete_busy"))
        self.assertEqual(len(self.max.deleted), 1)

    def test_a_command_without_a_topic_deletes_nothing(self):
        self.say("Опечатка")
        self.delete(thread=None)
        self.assertEqual(self.max.deleted, [])

    def test_a_reply_of_the_group_layout_without_a_topic_is_not_deleted(self):
        # a reply sent while the bridge lived in a group topic has no topic in the journal; a command without
        # a topic must not match it
        self.say("Опечатка")
        mid = self.sent_id()
        self.go(self.bridge.close())
        journal_mod.Journal(self.dir / "journal.jsonl").record(
            f"tg:{TG_DM}:7952", "sent_verified", source="bridge", chat_id=DM, max_message_id=mid,
            tg_chat_id=TG_DM, tg_message_id=7952)
        self.bridge = self.make_bridge()
        self.configure()
        self.delete(reply_to=7952, thread=None)
        self.assertEqual(self.max.deleted, [])

    def test_a_bridge_turned_off_before_the_deletion_runs_deletes_nothing(self):
        self.say("Опечатка")
        self.max.read_delay = 0.05  # the bridge is turned off while the deletion still reads MAX
        self.go(self.bridge.command({"tg_chat_id": TG_DM, "tg_message_id": CMD, "reply_to": 7900,
                                     "command": "delete", "block": False, "thread_id": self.thread(DM)}))
        self.go(self.bridge.configure_dm(dm_settings(enabled=False)))
        self.go(self.bridge.idle())
        self.assertEqual(self.max.deleted, [])


if __name__ == "__main__":
    unittest.main()
