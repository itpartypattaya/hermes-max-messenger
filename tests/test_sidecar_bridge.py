"""Requirements for the bridge, MAX → Telegram topic (plan step 9, part one: incoming).

What a person relies on:
- the bridge is off until the plugin turns it on; turning it on for the first time does not post
  the archive, only what comes after;
- a message from another person lands in the configured topic once, as plain text (no
  `parse_mode`), with a first line saying who wrote and where; a name cannot add lines to it or
  pretend to be someone else; attachments are named, never linked; a text too long for Telegram is
  cut with a mark;
- own messages, channels and groups that were not listed stay out;
- a message counts as delivered only after Telegram took it: a failure means a retry, never a loss,
  also across a sidecar restart; a message seen live and again when catching up is posted once;
- at most 20 posts a minute; what does not fit goes into one summary; Telegram's `429` pauses the
  bridge, nothing is dropped; a refusal (wrong chat, bot removed, bad token) stops the bridge until
  the plugin sends new settings, without hammering Telegram;
- after a gap (restart, reconnect, token not yet given) what came meanwhile is posted, after one note
  that some messages may be missing; no note when nothing came;
- the bot token comes only through `bridge_configure` and is never given back; a new token replaces
  the old one;
- the link Telegram message → MAX message survives a restart and is forgotten after 90 days.

MAX is a fake adapter shaped like `model_dump()` of PyMax 2.5.0 objects (live messages carry
`chat_id`, history ones do not; history comes oldest first). Telegram is a fake client.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from _fake_max import FakeConnection
from _helpers import sidecar_module

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
telegram_mod = sidecar_module("telegram")
contract = sidecar_module("contract")

ME, PEER, OTHER = 1001, 2002, 3003
DM, GROUP, OTHER_GROUP, CHANNEL, SAVED = 11, 12, 14, 15, 13
TG_CHAT, TG_THREAD = -1001234567890, 42
TOKEN = "123456:SECRET-BOT-TOKEN"
T0 = 1_800_000_000.0  # seconds; MAX times are milliseconds


def ms(seconds):
    return int(seconds * 1000)


def user(uid, name):
    return {"id": uid, "names": [{"name": name, "first_name": name, "last_name": None}],
            "phone": 79991234567, "link": "https://max.example/u"}


def chat(cid, kind, participants, title=None, last=T0):
    return {"id": cid, "type": kind, "title": title, "participants": {p: 0 for p in participants},
            "participants_count": len(participants), "last_event_time": ms(last),
            "link": "https://max.example/join/abc"}


def msg(mid, chat_id, sender, text="", t=T0, attaches=(), link=None):
    return {"id": mid, "chat_id": chat_id, "sender": sender, "text": text, "time": ms(t), "type": "USER",
            "attaches": [{"type": a, "url": "https://cdn.example/f", "token": "SECRET-TOKEN"} for a in attaches],
            "elements": [], "link": link, "status": None}


class Clock:
    def __init__(self, t=T0):
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds
        await asyncio.sleep(0)


class FakeMaxChats:
    def __init__(self):
        self.chats = {c["id"]: c for c in (
            chat(DM, "DIALOG", [ME, PEER]),
            chat(GROUP, "CHAT", [ME, PEER, OTHER], title="Соседи"),
            chat(OTHER_GROUP, "CHAT", [ME, OTHER], title="Работа"),
            chat(CHANNEL, "CHANNEL", [ME, OTHER], title="Новости"),
            chat(SAVED, "DIALOG", [ME]),
        )}
        self.people = {u["id"]: u for u in (user(PEER, "Олег Петров"), user(OTHER, "Ира"), user(ME, "Анна"))}
        self.history = {}  # chat_id → messages, oldest first, without chat_id (as PyMax gives them)
        self.messages = {}  # (chat_id, message_id) → message, for `get_message`
        self.calls = []

    def add(self, m):
        self.history.setdefault(m["chat_id"], []).append({**m, "chat_id": None})
        self.chats[m["chat_id"]]["last_event_time"] = max(self.chats[m["chat_id"]]["last_event_time"], m["time"])

    def me(self):
        return self.people[ME]

    async def chat(self, chat_id):
        self.calls.append(("chat", chat_id))
        await asyncio.sleep(0)
        return self.chats.get(chat_id)

    async def users(self, ids):
        self.calls.append(("users", tuple(ids)))
        await asyncio.sleep(0)
        return [self.people[i] for i in ids if i in self.people]

    async def fetch_chats(self, marker=None):
        self.calls.append(("fetch_chats", marker))
        await asyncio.sleep(0)
        return sorted(self.chats.values(), key=lambda c: -c["last_event_time"])

    async def fetch_history(self, chat_id, from_time=None, backward=30):
        self.calls.append(("fetch_history", chat_id))
        await asyncio.sleep(0)
        return [dict(m) for m in self.history.get(chat_id, [])[-backward:]]

    async def get_message(self, chat_id, message_id):
        self.calls.append(("get_message", chat_id))
        await asyncio.sleep(0)
        found = self.messages.get((chat_id, message_id))
        return dict(found) if found else None

    async def send_message(self, chat_id, text, reply_to=None):
        self.calls.append(("send_message", chat_id))
        raise AssertionError("the incoming bridge never sends to MAX")


class TelegramWire:
    """What reached Telegram, across every client the bridge made."""

    def __init__(self):
        self.posts = []    # {"chat_id", "thread_id", "text", "message_id", "token", "time"}
        self.errors = []   # exceptions raised by the next calls, in order
        self.calls = 0
        self.clients = []
        self.next_id = 7000
        self.reactions = []        # {"chat_id", "message_id", "emoji"}
        self.reaction_errors = []  # exceptions raised by the next set_reaction calls
        self.voice_errors = []     # exceptions raised by the next send_voice calls


class FakeTelegram:
    def __init__(self, token, wire, clock):
        self.token, self.wire, self.clock, self.closed = token, wire, clock, False
        wire.clients.append(self)

    async def send_message(self, chat_id, text, thread_id=None, reply_to=None):
        self.wire.calls += 1
        await asyncio.sleep(0)
        if self.wire.errors:
            raise self.wire.errors.pop(0)
        self.wire.next_id += 1
        self.wire.posts.append({"chat_id": chat_id, "thread_id": thread_id, "text": text,
                                "message_id": self.wire.next_id, "token": self.token, "time": self.clock(),
                                "reply_to": reply_to})
        return self.wire.next_id

    async def send_voice(self, chat_id, voice, caption, thread_id=None, duration=None):
        self.wire.calls += 1
        await asyncio.sleep(0)
        if self.wire.voice_errors:
            raise self.wire.voice_errors.pop(0)
        self.wire.next_id += 1
        self.wire.posts.append({"chat_id": chat_id, "thread_id": thread_id, "text": caption, "voice": voice,
                                "duration": duration, "message_id": self.wire.next_id, "token": self.token,
                                "time": self.clock(), "reply_to": None})
        return self.wire.next_id

    async def set_reaction(self, chat_id, message_id, emoji):
        await asyncio.sleep(0)
        if self.wire.reaction_errors:
            raise self.wire.reaction_errors.pop(0)
        self.wire.reactions.append({"chat_id": chat_id, "message_id": message_id, "emoji": emoji})

    async def close(self):
        self.closed = True


def settings(**over):
    base = {"enabled": True, "chat_id": TG_CHAT, "thread_id": TG_THREAD, "group_ids": [GROUP], "token": TOKEN}
    base.update(over)
    return base


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "bridge.db"
        self.clock = Clock()
        self.max = FakeMaxChats()
        self.wire = TelegramWire()
        self.loop = asyncio.new_event_loop()
        self.bridge = self.make_bridge()

    def tearDown(self):
        self.loop.run_until_complete(self.bridge.close())
        self.loop.close()
        self.tmp.cleanup()

    def make_bridge(self):
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.db, clock=self.clock),
            telegram_factory=lambda token: FakeTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep)

    def restart(self):
        self.loop.run_until_complete(self.bridge.close())
        self.bridge = self.make_bridge()

    def go(self, coro):
        return self.loop.run_until_complete(coro)

    def configure(self, **over):
        answer = self.go(self.bridge.configure(settings(**over)))
        self.go(self.bridge.idle())
        return answer

    def incoming(self, *messages):
        """Live messages, as PyMax hands them over; MAX keeps them in the history too."""
        for m in messages:
            self.max.add(m)
            self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())

    def texts(self):
        return [p["text"] for p in self.wire.posts]


class IncomingTest(BridgeCase):
    def test_nothing_is_posted_before_the_plugin_turns_the_bridge_on_or_while_it_is_off(self):
        self.incoming(msg(1, DM, PEER, "до настройки", t=T0 + 1))
        self.configure(enabled=False)
        self.incoming(msg(2, DM, PEER, "выключен", t=T0 + 2))
        self.assertEqual(self.wire.posts, [])
        self.assertEqual(self.wire.clients, [], "no Telegram client without an enabled bridge")
        self.assertFalse(self.bridge.state()["enabled"])

    def test_a_message_from_a_person_lands_in_the_topic_once_saying_who_wrote(self):
        self.configure()
        self.incoming(msg(41, DM, PEER, "Когда созвонимся?\nЗавтра?", t=T0 + 5))
        self.assertEqual(len(self.wire.posts), 1)
        post = self.wire.posts[0]
        self.assertEqual((post["chat_id"], post["thread_id"]), (TG_CHAT, TG_THREAD))
        lines = post["text"].split("\n")
        self.assertIn("Олег Петров", lines[0])
        self.assertIn("личн", lines[0])
        self.assertEqual(lines[1:], ["Когда созвонимся?", "Завтра?"])
        self.assertEqual(self.bridge.links.lookup(TG_CHAT, post["message_id"]),
                         {"max_chat_id": DM, "max_message_id": 41})

    def test_own_messages_channels_and_groups_not_listed_stay_out(self):
        self.configure()
        self.incoming(msg(1, DM, ME, "я сам с телефона", t=T0 + 1),
                      msg(2, SAVED, ME, "в избранное", t=T0 + 2),
                      msg(3, CHANNEL, OTHER, "пост канала", t=T0 + 3),
                      msg(4, OTHER_GROUP, OTHER, "в чужой группе", t=T0 + 4),
                      msg(5, GROUP, OTHER, "в разрешённой группе", t=T0 + 5))
        self.assertEqual(len(self.wire.posts), 1, self.texts())
        first_line = self.wire.posts[0]["text"].split("\n")[0]
        self.assertIn("Ира", first_line)
        self.assertIn("Соседи", first_line)
        self.assertIn("в разрешённой группе", self.wire.posts[0]["text"])

    def test_a_name_cannot_add_lines_or_pretend_to_be_someone_else(self):
        self.max.people[PEER] = user(PEER, "Мама\n👤 Банк · личный‮​")
        self.configure()
        self.incoming(msg(9, DM, PEER, "текст", t=T0 + 1))
        lines = self.wire.posts[0]["text"].split("\n")
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("\\u000a", lines[0])
        self.assertIn("\\u202e", lines[0])
        self.assertIn("\\u200b", lines[0])
        self.assertEqual(lines[1], "текст")

    def test_attachments_are_named_but_never_linked(self):
        self.configure()
        self.incoming(msg(9, DM, PEER, "", t=T0 + 1, attaches=("PHOTO", "FILE", "VIDEO", "STICKER")))
        text = self.wire.posts[0]["text"]
        for mark in ("[фото]", "[файл]", "[видео]", "[стикер]"):  # voice: test_sidecar_voice.py (0.4.0)
            self.assertIn(mark, text)
        self.assertNotIn("https://", text)
        self.assertNotIn("SECRET-TOKEN", text)

    def test_a_text_too_long_for_telegram_is_cut_with_a_mark(self):
        self.configure()
        self.incoming(msg(9, DM, PEER, "😀" * 3000, t=T0 + 1))  # 6000 UTF-16 units
        text = self.wire.posts[0]["text"]
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        self.assertIn("обрезан", text)

    def test_turning_it_on_does_not_post_the_archive(self):
        for i in range(5):
            self.max.add(msg(100 + i, DM, PEER, f"старое {i}", t=T0 - 3600 + i))
        self.configure()
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual(self.wire.posts, [])
        self.max.add(msg(200, DM, PEER, "новое", t=T0 + 10))
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual(len(self.wire.posts), 2, self.texts())  # the gap note, then the message
        self.assertIn("новое", self.wire.posts[-1]["text"])
        self.assertFalse(any("старое" in t for t in self.texts()))


class DeliveryTest(BridgeCase):
    def test_a_failed_post_is_retried_and_counted_once(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(None), contract.TelegramError(502)]
        self.incoming(msg(9, DM, PEER, "дойди", t=T0 + 1))
        self.assertEqual(len(self.wire.posts), 1)
        self.assertEqual(self.wire.calls, 3)
        self.assertGreater(len(self.clock.slept), 0, "a retry waits first")
        self.assertTrue(self.bridge.links.seen(DM, 9))

    def test_a_message_telegram_never_took_is_posted_after_a_restart(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(403)]
        self.incoming(msg(9, DM, PEER, "не потеряйся", t=T0 + 1))
        self.assertEqual(self.wire.posts, [])
        self.assertFalse(self.bridge.links.seen(DM, 9))
        self.restart()
        self.configure()
        self.assertTrue(any("не потеряйся" in t for t in self.texts()), self.texts())
        self.assertIn("пропуск", self.texts()[0])

    def test_a_message_seen_live_and_again_when_catching_up_is_posted_once(self):
        self.configure()
        self.incoming(msg(9, DM, PEER, "одно", t=T0 + 1))
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.restart()
        self.configure()
        self.go(self.bridge.on_message(msg(9, DM, PEER, "одно", t=T0 + 1)))
        self.go(self.bridge.idle())
        self.assertEqual(sum("одно" in t for t in self.texts()), 1, self.texts())

    def test_a_live_message_posted_by_the_catch_up_meanwhile_is_not_posted_again(self):
        self.configure()
        self.max.add(msg(9, DM, PEER, "одно", t=T0 + 1))
        release, asked = asyncio.Event(), []
        plain_users = self.max.users

        async def users(ids):
            asked.append(ids)
            if len(asked) == 1:
                await release.wait()  # the live path waits for the name of the sender
            return await plain_users(ids)
        self.max.users = users

        async def scenario():
            live = asyncio.ensure_future(self.bridge.on_message(msg(9, DM, PEER, "одно", t=T0 + 1)))
            while not asked:
                await asyncio.sleep(0)
            await self.bridge.on_ready()  # a reconnect meanwhile: the catch-up posts message 9
            await self.bridge.idle()
            release.set()
            await live
            await self.bridge.idle()

        self.go(scenario())
        self.assertEqual(sum("одно" in t for t in self.texts()), 1, self.texts())

    def test_twenty_posts_a_minute_at_most_and_the_rest_in_a_summary(self):
        self.configure()
        self.restart()  # a burst: 30 messages came while the new sidecar had no token yet
        for i in range(30):
            self.max.add(msg(300 + i, DM, PEER, f"сообщение {i}", t=T0 + 1 + i / 100))
        self.configure()
        times = [p["time"] for p in self.wire.posts]
        for start in times:
            self.assertLessEqual(sum(start <= t < start + 60 for t in times), 20)
        linked = [p for p in self.wire.posts if self.bridge.links.lookup(TG_CHAT, p["message_id"])]
        summaries = [p for p in self.wire.posts if p not in linked and "пропуск" not in p["text"]]
        self.assertTrue(summaries, "the overflow goes into a summary")
        counted = sum(int(next(w for w in p["text"].split() if w.isdigit())) for p in summaries)
        self.assertEqual(len(linked) + counted, 30, self.texts())
        for i in range(30):
            self.assertTrue(self.bridge.links.seen(DM, 300 + i), "a summarised message is not posted again")

    def test_telegram_429_pauses_the_bridge_and_drops_nothing(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(429, retry_after=7)]
        self.incoming(msg(9, DM, PEER, "после паузы", t=T0 + 1))
        self.assertIn(7, self.clock.slept)
        self.assertEqual(len(self.wire.posts), 1)

    def test_a_refusal_stops_the_bridge_until_new_settings_come(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(403)]
        self.incoming(msg(9, DM, PEER, "первое", t=T0 + 1), msg(10, DM, PEER, "второе", t=T0 + 2))
        self.assertEqual(self.wire.calls, 1, "no hammering after a refusal")
        self.assertEqual(self.bridge.state()["telegram"], "refused")
        self.configure()  # same settings, sent again by the plugin every few minutes
        self.assertEqual(self.wire.calls, 1)
        self.configure(token="123456:NEW-TOKEN")
        self.assertEqual([("первое" in t, "второе" in t) for t in self.texts()], [(True, False), (False, True)])

    def test_messages_waiting_for_one_chat_never_go_to_another(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(403)]
        self.incoming(msg(1, DM, PEER, "только для старого чата", t=T0 + 1))
        self.clock.t += 60
        self.configure(chat_id=TG_CHAT - 1)
        self.assertEqual(self.wire.posts, [])
        self.incoming(msg(2, DM, PEER, "новое", t=self.clock.t + 1))
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual([(p["chat_id"], p["text"].split("\n")[-1]) for p in self.wire.posts], [(TG_CHAT - 1, "новое")])

    def test_another_topic_of_the_same_chat_gets_what_waited(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(400)]  # a wrong topic id: posting stops until it is corrected
        self.incoming(msg(1, DM, PEER, "ждёт верной ветки", t=T0 + 1))
        self.configure(thread_id=TG_THREAD + 1)
        self.assertEqual([p["thread_id"] for p in self.wire.posts], [TG_THREAD + 1])

    def test_after_a_gap_what_came_meanwhile_follows_one_note(self):
        self.configure()
        self.restart()  # the new sidecar has no token yet: live messages cannot be posted
        self.clock.t += 600
        self.incoming(msg(9, DM, PEER, "пока не было токена", t=self.clock.t))
        self.incoming(msg(10, GROUP, OTHER, "и в группе", t=self.clock.t + 1))
        self.assertEqual(self.wire.posts, [])
        self.configure()
        texts = self.texts()
        self.assertEqual(len(texts), 3, texts)
        self.assertIn("пропуск", texts[0])
        self.assertIn("пока не было токена", texts[1])
        self.assertIn("и в группе", texts[2])

    def test_no_note_when_nothing_came(self):
        self.configure()
        self.incoming(msg(9, DM, PEER, "одно", t=T0 + 1))
        self.restart()
        self.configure()
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual(len(self.wire.posts), 1, self.texts())


class TokenTest(BridgeCase):
    def test_the_token_comes_only_through_configure_and_is_never_given_back(self):
        answer = self.configure()
        self.assertEqual([c.token for c in self.wire.clients], [TOKEN])
        self.assertNotIn("SECRET-BOT-TOKEN", json.dumps(answer))
        self.assertNotIn("SECRET-BOT-TOKEN", json.dumps(self.bridge.state()))
        self.assertEqual(self.bridge.state()["token"], "set")

    def test_a_new_token_replaces_the_old_one(self):
        self.configure()
        self.configure(token="123456:NEW-TOKEN")
        self.assertTrue(self.wire.clients[0].closed)
        self.incoming(msg(9, DM, PEER, "новым токеном", t=T0 + 1))
        self.assertEqual(self.wire.posts[0]["token"], "123456:NEW-TOKEN")

    def test_wrong_settings_are_refused_without_touching_the_bridge(self):
        self.configure()
        for bad in ({"chat_id": "-100"}, {"thread_id": True}, {"group_ids": "12"}, {"token": ""},
                    {"enabled": "true"}):
            answer = self.go(self.bridge.configure(settings(**bad)))
            self.assertEqual(answer["status"], "invalid_arguments", bad)
        self.assertEqual(len(self.wire.clients), 1)
        self.incoming(msg(9, DM, PEER, "работает", t=T0 + 1))
        self.assertEqual(len(self.wire.posts), 1)


class LinksTest(unittest.TestCase):
    def test_links_survive_a_restart_and_are_forgotten_after_90_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = Clock()
            db = Path(tmp) / "bridge.db"
            links = links_mod.Links(db, clock=clock)
            links.mark(DM, 9, ms(T0), tg_chat_id=TG_CHAT, tg_message_id=7001)
            links.close()
            again = links_mod.Links(db, clock=clock)
            self.assertEqual(again.lookup(TG_CHAT, 7001), {"max_chat_id": DM, "max_message_id": 9})
            again.close()
            clock.t += 91 * 24 * 3600
            later = links_mod.Links(db, clock=clock)
            self.assertIsNone(later.lookup(TG_CHAT, 7001))
            later.close()


class TelegramWireFormatTest(unittest.TestCase):
    def test_a_post_is_plain_text_into_the_topic_without_link_previews(self):
        body = telegram_mod.message_payload(TG_CHAT, "текст *не жирный* https://x.example", thread_id=TG_THREAD)
        self.assertNotIn("parse_mode", body)
        self.assertEqual(body["message_thread_id"], TG_THREAD)
        self.assertEqual(body["chat_id"], TG_CHAT)
        self.assertEqual(body["link_preview_options"], {"is_disabled": True})

    def test_an_edited_post_stays_plain_text_without_link_previews(self):
        body = telegram_mod.text_payload(TG_CHAT, 7001, "✏️ изменено в MAX https://x.example")
        self.assertNotIn("parse_mode", body)
        self.assertEqual((body["chat_id"], body["message_id"]), (TG_CHAT, 7001))
        self.assertEqual(body["link_preview_options"], {"is_disabled": True})

    def test_telegram_errors_keep_the_code_and_the_pause(self):
        e = telegram_mod.error_from(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}})
        self.assertEqual((e.status, e.retry_after), (429, 7))
        e = telegram_mod.error_from(403, {"ok": False, "error_code": 403, "description": "bot was kicked"})
        self.assertEqual((e.status, e.retry_after), (403, None))
        e = telegram_mod.error_from(502, None)
        self.assertEqual(e.status, 502)


if __name__ == "__main__":
    unittest.main()
