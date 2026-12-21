"""Requirements for «скрыть из моста» (plan 0.4.0, 01.12.2026), sidecar side.

What a person relies on:
- `!скрыть` (or `!блок`) as a reply to a bridge post hides its sender: nothing of theirs comes into
  the topic any more — live, after a gap, from the queue, in a summary — in dialogs and in groups;
  nothing changes in MAX, nothing is sent there;
- `!вернуть` shows that sender again, from now on: what came while they were hidden never shows up,
  also after a restart or a catch-up;
- the bot answers the command in the topic (who, what happened, how to undo); `!блок` adds that
  blocking in MAX is done by hand; a reply to that answer works for `!вернуть` too;
- one Telegram message is one command: a second delivery changes nothing (an old `!скрыть`
  delivered again after `!вернуть` does not hide the person again);
- a bridge post whose sender the bridge did not keep (posts of 0.3.0) is asked from MAX; when MAX
  cannot say, the bot says so and nothing changes;
- every post of the bot in the topic is remembered (bridge posts, gap note, summary, answers), so the
  hook can keep replies to any of them away from the model;
- a `bridge.db` of 0.3.0 opens and keeps its links.
"""
import sqlite3
import unittest

from _helpers import sidecar_module
from test_sidecar_bridge import (DM, GROUP, ME, OTHER, PEER, T0, TG_CHAT, TG_THREAD, BridgeCase, msg, settings)

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
contract = sidecar_module("contract")

CMD = 9100  # the Telegram message with the command


class HiddenCase(BridgeCase):
    def setUp(self):
        super().setUp()
        self.cmd_id = CMD

    def post_of(self, max_chat, max_message):
        for p in self.wire.posts:
            found = self.bridge.links.lookup(TG_CHAT, p["message_id"])
            if found == {"max_chat_id": max_chat, "max_message_id": max_message}:
                return p["message_id"]
        raise AssertionError(f"no bridge post of {max_chat}/{max_message}")

    def command(self, reply_to, command="hide", block=False, tg_message_id=None):
        if tg_message_id is None:
            self.cmd_id += 1
            tg_message_id = self.cmd_id
        answer = self.go(self.bridge.command({"tg_chat_id": TG_CHAT, "tg_message_id": tg_message_id,
                                              "reply_to": reply_to, "command": command, "block": block}))
        self.go(self.bridge.idle())
        return answer

    def answers(self):
        return [p for p in self.wire.posts if p.get("reply_to") is not None]


class HideTest(HiddenCase):
    def test_a_hidden_sender_stays_out_of_the_topic_in_dialogs_and_groups(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "скачайте приложение", t=T0 + 1))
        answer = self.command(self.post_of(DM, 1))
        self.assertEqual(answer["status"], "done")
        before = len(self.wire.posts)
        self.incoming(msg(2, DM, PEER, "ещё реклама", t=T0 + 2), msg(3, GROUP, PEER, "и в группе", t=T0 + 3))
        self.assertEqual(len(self.wire.posts), before, self.texts())
        self.assertTrue(self.bridge.links.seen(DM, 2) and self.bridge.links.seen(GROUP, 3),
                        "hidden messages are handled, so a catch-up does not bring them back")
        self.incoming(msg(4, GROUP, OTHER, "а это другой человек", t=T0 + 4))
        self.assertIn("а это другой человек", self.texts()[-1])

    def test_the_bot_answers_the_command_with_who_and_how_to_undo(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        answer = self.answers()[-1]
        self.assertEqual((answer["chat_id"], answer["thread_id"], answer["reply_to"]), (TG_CHAT, TG_THREAD, self.cmd_id))
        self.assertIn("Олег Петров", answer["text"])
        self.assertIn("!вернуть", answer["text"])
        self.assertNotIn("вручную", answer["text"])

    def test_block_hides_and_says_that_blocking_in_max_is_done_by_hand(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.assertEqual(self.command(self.post_of(DM, 1), block=True)["status"], "done")
        self.assertIn("вручную", self.answers()[-1]["text"])
        self.assertIn("MAX", self.answers()[-1]["text"])
        before = len(self.wire.posts)
        self.incoming(msg(2, DM, PEER, "ещё", t=T0 + 2))
        self.assertEqual(len(self.wire.posts), before)

    def test_nothing_is_sent_to_max(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        self.command(self.post_of(DM, 1), command="unhide")
        self.assertFalse([c for c in self.max.calls if c[0] not in ("chat", "users", "fetch_chats", "fetch_history")],
                         self.max.calls)

    def test_queued_and_summarised_messages_of_a_hidden_sender_are_not_posted(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "первое", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.wire.errors = [contract.TelegramError(403)]  # posting stops: the next ones wait in the queue
        self.incoming(msg(2, DM, PEER, "в очереди", t=T0 + 2), msg(3, GROUP, OTHER, "чужое", t=T0 + 3))
        self.command(post)
        self.configure(token="123456:NEW-TOKEN")  # posting goes on
        self.assertFalse(any("в очереди" in t for t in self.texts()), self.texts())
        self.assertTrue(any("чужое" in t for t in self.texts()), self.texts())
        self.assertTrue(self.bridge.links.seen(DM, 2))

    def test_a_catch_up_after_a_gap_leaves_hidden_senders_out_without_an_empty_note(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        before = len(self.wire.posts)
        self.restart()
        self.clock.t += 600
        self.max.add(msg(5, DM, PEER, "пока не было токена", t=self.clock.t))
        self.configure()
        self.assertEqual(len(self.wire.posts), before, self.texts())



class SummaryTest(HiddenCase):
    def make_bridge(self):
        return bridge_mod.Bridge(
            self._conn(), links_mod.Links(self.db, clock=self.clock),
            telegram_factory=lambda token: self._telegram(token), clock=self.clock, sleep=self.clock.sleep,
            per_minute=5)

    def _conn(self):
        from _fake_max import FakeConnection
        return FakeConnection(self.max)

    def _telegram(self, token):
        from test_sidecar_bridge import FakeTelegram
        return FakeTelegram(token, self.wire, self.clock)

    def test_the_summary_does_not_count_or_name_hidden_senders(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        shown = len(self.wire.posts)
        self.restart()
        for i in range(12):
            text = f"скрытое {i}" if i % 2 else f"видимое {i}"
            self.max.add(msg(300 + i, GROUP, PEER if i % 2 else OTHER, text, t=self.clock.t + 1 + i / 100))
        self.configure()
        new = self.texts()[shown:]
        self.assertTrue(any("не уместились" in t for t in new), new)
        self.assertFalse(any("Олег Петров" in t or "скрытое" in t for t in new), new)
        summary = next(t for t in new if "не уместились" in t)
        shown_visible = sum("видимое" in t for t in new)
        self.assertEqual(shown_visible + int(next(w for w in summary.split() if w.isdigit())), 6, new)


class UnhideTest(HiddenCase):
    def test_unhide_shows_only_what_comes_from_now_on(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.command(post)
        self.incoming(msg(2, DM, PEER, "пока скрыт", t=T0 + 2))
        self.assertEqual(self.command(post, command="unhide")["status"], "done")
        self.assertIn("Олег Петров", self.answers()[-1]["text"])
        self.incoming(msg(3, DM, PEER, "после возврата", t=T0 + 3))
        self.restart()
        self.clock.t += 600
        self.configure()
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        texts = self.texts()
        self.assertTrue(any("после возврата" in t for t in texts))
        self.assertFalse(any("пока скрыт" in t for t in texts), texts)

    def test_what_came_while_hidden_and_max_was_away_stays_out_after_unhide(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.command(post)
        self.clock.t = T0 + 20
        self.max.add(msg(2, DM, PEER, "пока скрыт", t=T0 + 10))  # MAX away: the bridge has not seen it
        self.command(post, command="unhide")
        self.max.add(msg(3, DM, PEER, "после возврата", t=T0 + 30))
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertFalse(any("пока скрыт" in t for t in self.texts()), self.texts())
        self.assertTrue(any("после возврата" in t for t in self.texts()), self.texts())

    def test_what_waited_in_a_stopped_queue_over_hide_and_unhide_stays_out(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.wire.errors = [contract.TelegramError(403)]  # posting stops: the next ones wait in the queue
        self.incoming(msg(2, DM, PEER, "ждало в очереди", t=T0 + 2), msg(3, GROUP, OTHER, "чужое", t=T0 + 3))
        self.command(post)
        self.clock.t = T0 + 20
        self.command(post, command="unhide")
        self.configure(token="123456:NEW-TOKEN")  # posting goes on
        self.incoming(msg(4, DM, PEER, "после возврата", t=T0 + 30))
        self.assertFalse(any("ждало в очереди" in t for t in self.texts()), self.texts())
        self.assertTrue(any("чужое" in t for t in self.texts()), self.texts())
        self.assertIn("после возврата", self.texts()[-1])

    def test_unhide_of_someone_who_was_not_hidden_drops_nothing(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "первое", t=T0 + 1))
        self.clock.t = T0 + 20
        self.max.add(msg(2, DM, PEER, "пока MAX был недоступен", t=T0 + 10))
        self.command(self.post_of(DM, 1), command="unhide")
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertIn("пока MAX был недоступен", self.texts()[-1])

    def test_unhide_works_as_a_reply_to_the_bots_answer(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        answer_post = self.answers()[-1]["message_id"]
        self.assertEqual(self.command(answer_post, command="unhide")["status"], "done")
        self.incoming(msg(2, DM, PEER, "снова видно", t=T0 + 2))
        self.assertIn("снова видно", self.texts()[-1])

    def test_a_second_delivery_of_a_command_changes_nothing(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.command(post, tg_message_id=5001)
        self.command(post, command="unhide", tg_message_id=5002)
        answers = len(self.answers())
        self.assertEqual(self.command(post, tg_message_id=5001)["status"], "duplicate")
        self.assertEqual(len(self.answers()), answers, "a redelivered command is not answered again")
        self.incoming(msg(2, DM, PEER, "всё ещё видно", t=T0 + 2))
        self.assertIn("всё ещё видно", self.texts()[-1])

    def test_hiding_twice_or_showing_a_shown_sender_says_so(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)
        self.assertEqual(self.command(post, command="unhide")["status"], "done")
        self.assertIn("не скрыт", self.answers()[-1]["text"])
        self.command(post)
        self.command(post)
        self.assertIn("уже скрыт", self.answers()[-1]["text"])


class AnotherChatTest(HiddenCase):
    def test_an_answer_naming_a_person_does_not_go_to_another_chat(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        post = self.post_of(DM, 1)

        async def command_then_move():  # the command is taken, its answer still waits when the settings come
            await self.bridge.command({"tg_chat_id": TG_CHAT, "tg_message_id": CMD, "reply_to": post,
                                       "command": "hide", "block": False})
            await self.bridge.configure(settings(chat_id=TG_CHAT - 1))
        self.go(command_then_move())
        self.go(self.bridge.idle())
        self.assertEqual([p["text"] for p in self.wire.posts if p["chat_id"] == TG_CHAT - 1], [])


class TargetTest(HiddenCase):
    def test_a_post_without_a_kept_sender_is_asked_from_max(self):
        self.configure()
        self.bridge.links.mark(DM, 50, T0 * 1000, tg_chat_id=TG_CHAT, tg_message_id=6050)  # 0.3.0: no sender
        self.max.messages = {(DM, 50): msg(50, DM, PEER, "старое", t=T0)}
        self.assertEqual(self.command(6050)["status"], "done")
        before = len(self.wire.posts)
        self.incoming(msg(51, DM, PEER, "новое", t=T0 + 5))
        self.assertEqual(len(self.wire.posts), before)

    def test_when_max_cannot_say_whose_post_it_is_nothing_changes(self):
        self.configure()
        self.bridge.links.mark(DM, 50, T0 * 1000, tg_chat_id=TG_CHAT, tg_message_id=6050)
        self.max.messages = {}
        self.assertEqual(self.command(6050)["status"], "unknown_sender")
        self.assertIn("❓", self.answers()[-1]["text"])
        self.incoming(msg(51, DM, PEER, "видно", t=T0 + 5))
        self.assertIn("видно", self.texts()[-1])

    def test_a_command_on_something_that_is_not_a_bot_post_changes_nothing(self):
        self.configure()
        self.assertEqual(self.command(123456)["status"], "not_a_bridge_message")
        self.assertIn("❓", self.answers()[-1]["text"])

    def test_wrong_arguments_and_a_bridge_without_settings(self):
        self.assertEqual(self.command(1)["status"], "bridge_not_ready")
        self.configure()
        for bad in ({"command": "block"}, {"block": "yes"}, {"reply_to": "1"}, {"tg_chat_id": None}):
            args = {"tg_chat_id": TG_CHAT, "tg_message_id": 1, "reply_to": 1, "command": "hide", "block": False}
            args.update(bad)
            self.assertEqual(self.go(self.bridge.command(args))["status"], "invalid_arguments", bad)


class BotPostsTest(HiddenCase):
    def test_every_post_of_the_bot_is_remembered(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "реклама", t=T0 + 1))
        self.command(self.post_of(DM, 1))
        self.restart()
        self.clock.t += 600
        self.max.add(msg(2, GROUP, OTHER, "пока не было токена", t=self.clock.t))
        self.configure()
        db = self.db
        for p in self.wire.posts:
            self.assertIsNotNone(links_mod.find_target(db, TG_CHAT, p["message_id"]), p["text"][:40])
        self.assertIsNone(links_mod.find_target(db, TG_CHAT, 999999))
        kinds = {links_mod.find_target(db, TG_CHAT, p["message_id"])["kind"] for p in self.wire.posts}
        self.assertEqual(kinds, {"message", "post"})


class OldDatabaseTest(unittest.TestCase):
    def test_a_bridge_db_of_0_3_0_opens_and_keeps_its_links(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bridge.db"
            db = sqlite3.connect(str(path))
            db.execute("CREATE TABLE seen (max_chat_id INTEGER NOT NULL, max_message_id INTEGER NOT NULL, "
                       "time_ms INTEGER NOT NULL, tg_chat_id INTEGER, tg_message_id INTEGER, created REAL NOT NULL, "
                       "PRIMARY KEY (max_chat_id, max_message_id))")
            db.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            import time
            db.execute("INSERT INTO seen VALUES (11, 77, 1, ?, 7001, ?)", (TG_CHAT, time.time()))
            db.commit()
            db.close()
            self.assertEqual(links_mod.find_target(path, TG_CHAT, 7001)["kind"], "message",
                             "the hook reads an old database before the new sidecar opened it")
            links = links_mod.Links(path)
            try:
                self.assertEqual(links.lookup(TG_CHAT, 7001), {"max_chat_id": 11, "max_message_id": 77})
                links.mark(11, 78, 2, tg_chat_id=TG_CHAT, tg_message_id=7002, sender_id=PEER)
                self.assertEqual(links.sender_of(TG_CHAT, 7002)["sender_id"], PEER)
                self.assertIsNone(links.sender_of(TG_CHAT, 7001)["sender_id"])
            finally:
                links.close()


if __name__ == "__main__":
    unittest.main()
