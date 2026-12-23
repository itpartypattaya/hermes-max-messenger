"""Requirements for the bridge, Telegram topic → MAX (plan step 9, part two: replies), sidecar side.

What a person relies on:
- a reply in the topic to a bridge post goes to the MAX chat of that post, as a reply to that MAX
  message, with the text exactly as typed; the sidecar answers the plugin at once (`accepted`,
  on disk first) and sends afterwards;
- one Telegram message is one MAX send at most: a second delivery of it (Hermes redelivers after a
  restart) sends nothing, also after a sidecar restart;
- the outcome shows on the person's reply: a 👍 reaction when MAX has the message as sent
  (Telegram lets a bot react only with emoji of a fixed list, ✅ is not among them); otherwise a
  short answer to the reply: ⚠️ sent but not confirmed, ❓ unknown, ❌ not sent; never a retry on
  its own, and "do not send again" whenever MAX may have it;
- only text goes to MAX: a reply with a photo, voice or file sends nothing and says so (❌);
- MAX not connected → nothing sent, ❌; a post the bridge does not know (or forgot after 90 days)
  → nothing sent; a sidecar without the bridge settings yet → nothing sent, the plugin is told;
- a reply cut by a sidecar crash is not lost silently: after the restart its author gets ❌ (not
  started) or ❓ (may have reached MAX) once the bridge has its token again.

MAX is the fake of `_fake_max.py`; Telegram is the fake client of `test_sidecar_bridge.py`.
"""
import asyncio
import json
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from _fake_max import ME, PEER, FakeConnection, FakeMax
from _helpers import POSIX, sidecar_module
from test_sidecar_bridge import TG_CHAT, TG_THREAD, TOKEN, Clock, FakeTelegram, TelegramWire, settings

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
journal_mod = sidecar_module("journal")
telegram_mod = sidecar_module("telegram")
contract = sidecar_module("contract")

DM = 11           # the dialog with PEER in FakeMax
MAX_MESSAGE = 77  # PEER's message in it
POST = 7001       # the bridge post of that message in the topic
REPLY = 7100      # the person's reply to the post
# ReactionTypeEmoji of the Bot API (10.5, 22.11.2026): part of the fixed list a bot may react with.
BOT_REACTIONS = {"👍", "👎", "👌", "🤔", "👀", "🙏", "🤷", "🔥", "🎉", "💯"}


class MaxFake(FakeMax):
    """FakeMax with nothing new to catch up on."""

    async def fetch_chats(self, marker=None):
        return []

    async def fetch_history(self, chat_id, from_time=None, backward=30):
        return []


class ReplyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        self.max = MaxFake()
        self.conn = FakeConnection(self.max)
        self.wire = TelegramWire()
        self.loop = asyncio.new_event_loop()
        links = links_mod.Links(self.dir / "bridge.db", clock=self.clock)
        links.mark(DM, MAX_MESSAGE, 1_700_000_000_000, tg_chat_id=TG_CHAT, tg_message_id=POST)
        links.close()
        self.bridge = self.make_bridge()

    def tearDown(self):
        self.loop.run_until_complete(self.bridge.close())
        self.loop.close()
        self.tmp.cleanup()

    def make_bridge(self, notices=()):
        return bridge_mod.Bridge(
            self.conn, links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"), notices=list(notices),
            telegram_factory=lambda token: FakeTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep)

    def restart(self):
        self.loop.run_until_complete(self.bridge.close())
        journal = journal_mod.Journal(self.dir / "journal.jsonl")
        recovered = journal.recover()
        self.bridge = self.make_bridge(notices=[journal.last(k) for k in recovered])

    def go(self, coro):
        return self.loop.run_until_complete(coro)

    def configure(self):
        self.go(self.bridge.configure(settings()))
        self.go(self.bridge.idle())

    def reply(self, text="Созвонимся в 18:00", *, message_id=REPLY, reply_to=POST, media=False, wait=True):
        answer = self.go(self.bridge.reply({"tg_chat_id": TG_CHAT, "tg_message_id": message_id,
                                            "reply_to": reply_to, "text": text, "media": media}))
        if wait:
            self.go(self.bridge.idle())
        return answer

    def journal(self):
        lines = (self.dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def answers(self):
        """Texts the bot posted as answers to the person's reply."""
        return [p["text"] for p in self.wire.posts if p["reply_to"] == REPLY]


class ReplyTest(ReplyCase):
    def test_a_reply_goes_to_the_chat_of_the_post_as_a_reply_to_its_message(self):
        self.configure()
        answer = self.reply("Созвонимся в 18:00, **жду**")
        self.assertEqual(answer["status"], "accepted")
        self.assertEqual(self.max.sent, [(DM, "Созвонимся в 18:00, **жду**", MAX_MESSAGE)])
        self.assertEqual(self.wire.reactions, [{"chat_id": TG_CHAT, "message_id": REPLY, "emoji": "👍"}])
        self.assertEqual(self.answers(), [], "a verified send answers with a reaction, not a post")
        last = self.journal()[-1]
        self.assertEqual((last["state"], last["source"], last["chat_id"], last["tg_chat_id"],
                          last["tg_message_id"]), ("sent_verified", "bridge", DM, TG_CHAT, REPLY))

    def test_the_plugin_gets_its_answer_before_the_send_and_the_journal_has_it_first(self):
        self.configure()
        self.max.send_delay = 30  # MAX hangs: the answer must not wait for it
        started = time.monotonic()
        answer = self.reply(wait=False)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(answer["status"], "accepted")
        states = [r["state"] for r in self.journal()]
        self.assertEqual(states[0], "accepted")
        self.assertNotIn("sent_verified", states)

    def test_the_reaction_is_one_a_bot_may_set(self):
        self.assertIn(bridge_mod.SENT_REACTION, BOT_REACTIONS)

    def test_a_second_delivery_of_the_same_telegram_message_sends_nothing(self):
        self.configure()
        self.reply()
        self.assertEqual(self.reply()["status"], "duplicate")
        self.restart()
        self.configure()
        self.assertEqual(self.reply()["status"], "duplicate")
        self.assertEqual(len(self.max.sent), 1)
        self.assertEqual(len(self.wire.reactions), 1)

    def test_a_reply_with_media_sends_nothing_and_says_only_text_goes(self):
        self.configure()
        for i, (text, media) in enumerate((("подпись к фото", True), ("", False), ("   ", False))):
            self.assertEqual(self.reply(text, message_id=REPLY + i, media=media)["status"], "refused", text)
        self.assertEqual(self.max.sent, [])
        self.assertEqual(len(self.answers()), 1)
        self.assertIn("❌", self.answers()[0])
        self.assertIn("только текст", self.answers()[0])

    def test_a_command_the_hook_did_not_take_never_goes_to_max(self):
        """0.4.0: a text starting with "!" is a bridge command; should one reach `reply` (an older hook,
        a typo the hook missed), nothing goes to MAX and the person is told why."""
        self.configure()
        for i, text in enumerate(("!скрыть", "  !вернуть", "!что-то не то", "Да, жду\n  !скрыть")):
            answer = self.reply(text, message_id=REPLY + i)
            self.assertEqual((answer["status"], answer.get("reason")), ("refused", "command"), text)
        self.assertEqual(self.max.sent, [])
        posted = [p["text"] for p in self.wire.posts if p["reply_to"] is not None]
        self.assertEqual(len(posted), 4)
        self.assertTrue(all("❌" in t and "«!»" in t for t in posted), posted)

    def test_unknown_or_forgotten_posts_send_nothing(self):
        self.configure()
        self.assertEqual(self.reply(reply_to=POST + 1)["status"], "not_a_bridge_message")
        self.clock.t += 91 * 24 * 3600
        self.assertEqual(self.reply(message_id=REPLY + 1)["status"], "not_a_bridge_message")
        self.assertEqual(self.max.sent, [])
        self.assertEqual(self.wire.posts, [])

    def test_a_sidecar_without_the_bridge_settings_sends_nothing(self):
        self.assertEqual(self.reply()["status"], "bridge_not_ready")
        self.assertEqual(self.max.sent, [])
        self.assertFalse((self.dir / "journal.jsonl").exists() and self.journal())

    def test_max_not_connected_sends_nothing_and_says_so(self):
        self.configure()
        self.conn.state = "reconnecting"
        self.assertEqual(self.reply()["status"], "refused")
        self.assertEqual(self.max.sent, [])
        self.assertIn("❌", self.answers()[0])
        self.assertEqual(self.journal()[-1]["state"], "failed_before_send")

    def test_bad_arguments_are_refused(self):
        self.configure()
        for args in ({}, {"tg_chat_id": TG_CHAT, "tg_message_id": "7100", "reply_to": POST, "text": "x",
                          "media": False},
                     {"tg_chat_id": TG_CHAT, "tg_message_id": REPLY, "reply_to": POST, "text": 5, "media": False},
                     {"tg_chat_id": True, "tg_message_id": REPLY, "reply_to": POST, "text": "x", "media": False},
                     {"tg_chat_id": TG_CHAT, "tg_message_id": REPLY, "reply_to": POST, "text": "x", "media": "no"}):
            self.assertEqual(self.go(self.bridge.reply(args))["status"], "invalid_arguments", args)
        self.assertEqual(self.max.sent, [])


class OutcomeTest(ReplyCase):
    def test_max_refusing_answers_not_sent(self):
        self.configure()
        self.max.send_error = contract.NotSent("refused")
        self.reply()
        self.assertEqual(len(self.max.sent), 1)
        self.assertEqual(len(self.answers()), 1)
        self.assertIn("❌", self.answers()[0])
        self.assertEqual(self.wire.reactions, [])

    def test_an_unknown_outcome_is_never_retried_and_says_do_not_send_again(self):
        self.configure()
        self.max.send_error = ConnectionError("lost")
        self.reply()
        self.assertEqual(len(self.max.sent), 1)
        self.assertIn("❓", self.answers()[0])
        self.assertIn("повторно", self.answers()[0])
        self.assertEqual(self.journal()[-1]["state"], "unknown")

    def test_a_send_that_does_not_read_back_the_same_is_not_confirmed(self):
        self.configure()
        self.max.stored_text = "другой текст"
        self.reply()
        self.assertIn("⚠️", self.answers()[0])
        self.assertIn("повторно", self.answers()[0])
        self.assertEqual(self.wire.reactions, [])

    def test_a_refused_reaction_still_tells_the_person_it_went(self):
        self.configure()
        self.wire.reaction_errors.append(contract.TelegramError(400))
        self.reply()
        self.assertEqual(len(self.max.sent), 1)
        self.assertEqual(len(self.answers()), 1)
        self.assertIn("✅", self.answers()[0])


class RestartTest(ReplyCase):
    def test_a_reply_cut_by_a_restart_is_answered_once_the_token_is_back(self):
        journal = journal_mod.Journal(self.dir / "journal.jsonl")
        ids = {"source": "bridge", "chat_id": DM, "tg_chat_id": TG_CHAT}
        journal.record(f"tg:{TG_CHAT}:{REPLY}", "accepted", tg_message_id=REPLY, **ids)
        journal.record(f"tg:{TG_CHAT}:{REPLY + 1}", "accepted", tg_message_id=REPLY + 1, **ids)
        journal.record(f"tg:{TG_CHAT}:{REPLY + 1}", "started", tg_message_id=REPLY + 1, **ids)
        self.restart()
        self.go(asyncio.sleep(0))
        self.assertEqual(self.wire.posts, [], "nothing can be posted before the token comes")
        self.configure()
        by_reply = {p["reply_to"]: p["text"] for p in self.wire.posts}
        self.assertIn("❌", by_reply[REPLY])
        self.assertIn("❓", by_reply[REPLY + 1])
        self.assertEqual(self.max.sent, [])
        self.assertEqual(self.reply()["status"], "duplicate")


class MainWiringTest(unittest.TestCase):
    """The running sidecar takes `bridge_reply`, and answers replies a crash cut once it has the token."""

    @unittest.skipUnless(POSIX, "sidecar.main needs fcntl")
    def test_the_sidecar_takes_replies_and_answers_the_ones_a_restart_cut(self):
        main = sidecar_module("main")
        protocol = sidecar_module("protocol")
        wire, clock = TelegramWire(), Clock()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            journal_mod.Journal(data_dir / "journal.jsonl").record(
                f"tg:{TG_CHAT}:{REPLY}", "accepted", source="bridge", chat_id=DM, tg_chat_id=TG_CHAT,
                tg_message_id=REPLY)
            reply = {"tg_chat_id": TG_CHAT, "tg_message_id": REPLY + 1, "reply_to": POST, "text": "x",
                     "media": False}

            async def go():
                dispatcher = main.make_dispatcher(data_dir)
                try:
                    before = await dispatcher.handle(protocol.request("bridge_reply", reply, timeout=5))
                    await dispatcher.handle(protocol.request("bridge_configure", settings(), timeout=5))
                    for _ in range(200):
                        if len(wire.posts) == 2:
                            break
                        await asyncio.sleep(0.005)
                    return before
                finally:
                    await dispatcher.aclose()

            with unittest.mock.patch.object(telegram_mod, "Telegram",
                                            lambda token: FakeTelegram(token, wire, clock)):
                before = asyncio.run(go())
        self.assertEqual(before["status"], "bridge_not_ready")
        # the account is not signed in here, so the topic also hears, once, that the bridge needs a sign-in
        self.assertEqual([(p["reply_to"], p["text"][:1]) for p in wire.posts], [(REPLY, "❌"), (None, "⚠")])
        self.assertIn("hermes max-messenger login", wire.posts[1]["text"])


class ReactionWireFormatTest(unittest.TestCase):
    def test_a_reaction_is_one_plain_emoji(self):
        self.assertEqual(telegram_mod.reaction_payload(TG_CHAT, REPLY, "👍"),
                         {"chat_id": TG_CHAT, "message_id": REPLY,
                          "reaction": [{"type": "emoji", "emoji": "👍"}]})


if __name__ == "__main__":
    unittest.main()
