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


class BridgeRedactionTest(unittest.TestCase):
    """The bridge log carries codes and counts only: no token, text, name or id of a person."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stream = io.StringIO()
        log.configure(self.stream)

    def tearDown(self):
        log.reset()
        self.tmp.cleanup()

    def test_failing_telegram_and_max_leave_no_secret_in_the_log(self):
        bridge = sidecar_module("bridge")
        links = sidecar_module("links")
        contract = sidecar_module("contract")
        token = "123456:SECRET-BOT-TOKEN"

        class BrokenTelegram:
            calls = 0

            def __init__(self, token):
                pass

            async def send_message(self, chat_id, text, thread_id=None, reply_to=None):
                BrokenTelegram.calls += 1
                if BrokenTelegram.calls == 1:
                    raise contract.TelegramError(None)
                raise contract.TelegramError(403)

            async def close(self):
                pass

        fake = FakeMax()
        fake.store[(11, 78)] = {**fake.store[(11, 77)], "id": 78, "time": 1_900_000_000_000}

        async def broken_users(ids):
            raise RuntimeError(f"users failed {TEXT} {token}")
        fake.users = broken_users
        listed = []

        async def broken_list(marker=None):
            listed.append(marker)
            if len(listed) == 1:
                raise RuntimeError(f"chats failed {TEXT} {token}")
            return []
        fake.fetch_chats = broken_list

        async def go():
            async def no_sleep(seconds):
                pass
            b = bridge.Bridge(FakeConnection(fake), links.Links(Path(self.tmp.name) / "bridge.db"),
                              telegram_factory=BrokenTelegram, sleep=no_sleep)
            await b.configure({"enabled": True, "chat_id": -100123, "thread_id": 5, "group_ids": [],
                               "token": token})
            await b.on_message({**fake.store[(11, 77)], "chat_id": 11, "time": 1_900_000_000_000,
                                "text": TEXT})
            await b.idle()
            await b.close()

        asyncio.run(go())
        written = self.stream.getvalue()
        self.assertIn("bridge", written)
        for secret in SECRETS + ("Позвони", "SECRET-BOT-TOKEN", "Олег", "2002"):
            self.assertNotIn(secret, written)

    def test_a_summary_and_a_catch_up_log_counts_only(self):
        from test_sidecar_bridge import PEER, FakeMaxChats, FakeTelegram, TelegramWire, msg, DM, T0, Clock
        bridge = sidecar_module("bridge")
        links = sidecar_module("links")
        fake, wire, clock = FakeMaxChats(), TelegramWire(), Clock()

        async def go():
            def make():
                return bridge.Bridge(FakeConnection(fake), links.Links(Path(self.tmp.name) / "bridge.db", clock=clock),
                                     telegram_factory=lambda token: FakeTelegram(token, wire, clock),
                                     clock=clock, sleep=clock.sleep, per_minute=3)
            settings = {"enabled": True, "chat_id": -100123, "thread_id": 5, "group_ids": [], "token": "1:T"}
            b = make()
            await b.configure(settings)
            await b.close()
            for i in range(6):
                fake.add(msg(50 + i, DM, PEER, f"{TEXT} {i}", t=T0 + 1 + i))
            b = make()
            await b.configure(settings)
            await b.idle()
            await b.close()

        asyncio.run(go())
        written = self.stream.getvalue()
        self.assertTrue(any("ещё" in p["text"] for p in wire.posts), "the scenario makes a summary")
        self.assertIn("summary", written)
        for secret in SECRETS + ("Позвони", "Олег", str(PEER)):
            self.assertNotIn(secret, written)


    def test_a_failing_reply_to_max_leaves_no_text_in_the_log_or_the_journal(self):
        from test_sidecar_replies import DM, MAX_MESSAGE, POST, REPLY, MaxFake
        from test_sidecar_bridge import FakeTelegram, TelegramWire, settings, TG_CHAT
        bridge = sidecar_module("bridge")
        links = sidecar_module("links")
        wire = TelegramWire()
        path = Path(self.tmp.name) / "journal.jsonl"

        async def go():
            for error in (ConnectionError(f"lost {TEXT}"), send_mod_not_sent(f"refused {TEXT}")):
                fake = MaxFake()
                fake.send_error = error
                db = links.Links(Path(self.tmp.name) / "bridge.db")
                db.mark(DM, MAX_MESSAGE, 1_700_000_000_000, tg_chat_id=TG_CHAT, tg_message_id=POST)
                b = bridge.Bridge(FakeConnection(fake), db, journal=journal_mod.Journal(path),
                                  telegram_factory=lambda token: FakeTelegram(token, wire, lambda: 0))
                await b.configure(settings())
                await b.reply({"tg_chat_id": TG_CHAT, "tg_message_id": REPLY + len(wire.posts), "reply_to": POST,
                               "text": TEXT, "media": False})
                await b.idle()
                await b.close()

        asyncio.run(go())
        self.assertEqual(len(wire.posts), 2, "both failures are answered in the topic")
        written = {"log": self.stream.getvalue(), "journal": path.read_text(encoding="utf-8")}
        self.assertIn("bridge", written["log"])
        for where, text in written.items():
            for secret in SECRETS + ("Позвони", "SECRET-BOT-TOKEN"):
                self.assertNotIn(secret, text, where)


def send_mod_not_sent(text):
    return sidecar_module("contract").NotSent(text)


if __name__ == "__main__":
    unittest.main()
