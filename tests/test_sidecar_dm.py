"""Requirements for the bridge in a direct chat with the bot, sidecar side (0.5.0).

What a person relies on:
- every MAX chat has its own topic in the direct chat; each post of a MAX chat (text, voice, answers
  to commands, outcomes of sends) lands in that topic and nowhere else, never in the chat without a
  topic; the first post of a topic says that what is written there goes to that person in MAX, and
  comes before anything else in it, also after a crash;
- turning the bridge on opens topics for the dialogs of the last 14 days (all pages of the chat list),
  without hidden senders and the chat with oneself, and posts nothing of the archive; doing it again
  opens nothing new; one MAX chat never gets two topics at once;
- two people with the same name get topics that can be told apart;
- a topic Telegram refuses to post to (deleted, closed) is made again once; a MAX chat whose topic
  cannot be made waits and is tried again later, without holding other chats; three chats in a row
  whose topics cannot be made, or a bad token, stop the bridge as before;
- after a gap, messages go to their topics; a chat with more than the bridge reads says so in its topic;
- what the person writes in a topic (`bridge_say`) goes to that MAX chat once: text, a photo, a file, a
  voice message; a file too big, a file MAX did not take, a quote of another chat → not sent, said
  so; a send counts as checked only when MAX has the attachment too;
- the old layout (a negative chat id with one topic) does not take a direct chat, and the direct-chat
  layout does not take a group;
- the log has no names, texts or file ids.
"""
import asyncio
import json
import logging
import struct
import tempfile
import unittest
from pathlib import Path

from _fake_max import FakeConnection, fake_format
from _helpers import sidecar_module
from test_sidecar_bridge import (CHANNEL, DM, GROUP, ME, OTHER, PEER, SAVED, T0, TOKEN, Clock, FakeMaxChats,
                                 FakeTelegram, TelegramWire, chat, ms, msg, user)

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
journal_mod = sidecar_module("journal")
contract = sidecar_module("contract")

TG_DM = 900100200
DAY = 24 * 3600
NAMESAKE, NAMESAKE_DM, OLD_DM = 4004, 16, 17
SAY_ID = 7900


def dm_settings(**over):
    base = {"enabled": True, "chat_id": TG_DM, "group_ids": [GROUP], "token": TOKEN}
    base.update(over)
    return base


def ogg(seconds):
    """The last Ogg page of an Opus stream: its granule position counts 48 kHz samples."""
    return b"OggS\x00\x04" + struct.pack("<q", seconds * 48000) + b"\x00" * 40


class DmMax(FakeMaxChats):
    """MAX for the direct-chat bridge: chats in pages, and sends with an attachment."""

    def __init__(self):
        super().__init__()
        self.page_size = 50
        self.sent = []            # (chat_id, text, reply_to, attachment kind or None)
        self.attachments = []     # the attachments as handed to the adapter
        self.store = {}
        self.upload_error = None
        self.drop_attachment = False
        self.send_delay = 0.0     # real seconds `send_message` waits (a MAX that hangs)
        self._next = 900

    async def fetch_chats(self, marker=None):
        self.calls.append(("fetch_chats", marker))
        await asyncio.sleep(0)
        chats = sorted(self.chats.values(), key=lambda c: -c["last_event_time"])
        if marker is not None:
            chats = [c for c in chats if c["last_event_time"] < marker]
        return chats[: self.page_size]

    def canonical(self, text):
        return fake_format(text)

    async def send_message(self, chat_id, text, reply_to=None, attachment=None, literal=False):
        self.calls.append(("send_message", chat_id))
        self.sent.append((chat_id, text, reply_to, None if attachment is None else attachment["kind"]))
        if attachment is not None:
            self.attachments.append(attachment)
            if self.upload_error is not None:
                raise self.upload_error
        await asyncio.sleep(self.send_delay)
        self._next += 1
        kind = {"photo": "PHOTO", "document": "FILE", "audio": "FILE", "video": "VIDEO", "voice": "AUDIO"}
        attaches = [] if attachment is None or self.drop_attachment else [{"type": kind[attachment["kind"]]}]
        link = {"type": "REPLY", "message": {"id": reply_to}} if reply_to else None
        text, elements = (text, []) if literal else fake_format(text)  # as PyMax does before sending
        kept = {"id": self._next, "chat_id": chat_id, "sender": ME, "text": text, "elements": elements,
                "link": link, "attaches": attaches, "time": ms(T0)}
        self.store[(chat_id, self._next)] = kept
        return dict(kept)

    async def get_message(self, chat_id, message_id):
        await asyncio.sleep(0)
        found = self.store.get((chat_id, message_id))
        return dict(found) if found else None


class DmWire(TelegramWire):
    def __init__(self):
        super().__init__()
        self.topics = []        # {"chat_id", "name", "thread_id"}
        self.topic_errors = []  # exceptions raised by the next createForumTopic calls
        self.dead = {}          # thread_id → how many more posts there fail with 400
        self.next_thread = 300
        self.files = {}         # file_id → (bytes, name)
        self.pins = []          # (chat_id, message_id, disable_notification)
        self.pin_errors = []    # exceptions raised by the next pinChatMessage calls


class DmTelegram(FakeTelegram):
    async def create_forum_topic(self, chat_id, name):
        self.wire.calls += 1
        await asyncio.sleep(0)
        if self.wire.topic_errors:
            raise self.wire.topic_errors.pop(0)
        self.wire.next_thread += 1
        self.wire.topics.append({"chat_id": chat_id, "name": name, "thread_id": self.wire.next_thread})
        return self.wire.next_thread

    def _dead(self, thread_id):
        if self.wire.dead.get(thread_id, 0) > 0:
            self.wire.dead[thread_id] -= 1
            raise contract.TelegramError(400)

    async def send_message(self, chat_id, text, thread_id=None, reply_to=None):
        self._dead(thread_id)
        return await super().send_message(chat_id, text, thread_id, reply_to)

    async def send_voice(self, chat_id, voice, caption, thread_id=None, duration=None):
        self._dead(thread_id)
        return await super().send_voice(chat_id, voice, caption, thread_id, duration)

    async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
        await asyncio.sleep(0)
        if self.wire.pin_errors:
            raise self.wire.pin_errors.pop(0)
        self.wire.pins.append((chat_id, message_id, disable_notification))

    async def get_file(self, file_id, max_bytes):
        await asyncio.sleep(0)
        if file_id not in self.wire.files:
            raise contract.TelegramError(400)
        return self.wire.files[file_id]


class DmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        self.max = DmMax()
        self.wire = DmWire()
        self.loop = asyncio.new_event_loop()
        self.bridge = self.make_bridge()

    def tearDown(self):
        self.loop.run_until_complete(self.bridge.close())
        self.loop.close()
        self.tmp.cleanup()

    def make_bridge(self, notices=()):
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"), notices=list(notices),
            telegram_factory=lambda token: DmTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch)

    async def fetch(self, url):
        return b"OggS-voice"

    def restart(self):
        self.loop.run_until_complete(self.bridge.close())
        journal = journal_mod.Journal(self.dir / "journal.jsonl")
        recovered = journal.recover()
        self.bridge = self.make_bridge(notices=[journal.last(k) for k in recovered])

    def go(self, coro):
        return self.loop.run_until_complete(coro)

    def configure(self, **over):
        answer = self.go(self.bridge.configure_dm(dm_settings(**over)))
        self.go(self.bridge.idle())
        return answer

    def incoming(self, *messages):
        for m in messages:
            self.max.add(m)
            self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())

    def thread(self, max_chat):
        topic = self.bridge.links.topic_of(TG_DM, max_chat)
        return None if topic is None else topic["thread_id"]

    def posts_in(self, thread):
        return [p["text"] for p in self.wire.posts if p["thread_id"] == thread]

    def say(self, text="Буду в 18", *, thread=None, message_id=SAY_ID, reply_to=None, file=None, wait=True):
        answer = self.go(self.bridge.say({"tg_chat_id": TG_DM, "thread_id": thread or self.thread(DM),
                                          "tg_message_id": message_id, "text": text, "reply_to": reply_to,
                                          "file": file}))
        if wait:
            self.go(self.bridge.idle())
        return answer

    def journal(self):
        lines = (self.dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def answers(self, message_id=SAY_ID):
        return [p for p in self.wire.posts if p["reply_to"] == message_id]


class MaxAwayTest(DmCase):
    def away(self, state):
        self.bridge._conn.state = state

    def test_max_gone_for_long_is_said_in_the_topic_of_the_last_message_never_outside_topics(self):
        self.away("disconnected")
        self.configure()
        self.assertEqual(self.wire.posts, [], "no topic yet: nowhere to say it")
        self.away("ready")
        self.go(self.bridge.on_ready())
        self.incoming(msg(1, DM, PEER, "раз", t=T0 + 1), msg(2, GROUP, OTHER, "два", t=T0 + 2))
        self.clock.t += 10
        self.incoming(msg(3, DM, PEER, "три", t=T0 + 3))
        before = len(self.wire.posts)
        self.away("disconnected")
        self.go(self.bridge.on_down())
        self.go(self.bridge.idle())
        said = self.wire.posts[before:]
        self.assertEqual([p["thread_id"] for p in said], [self.thread(DM)])
        self.assertIn("hermes max-messenger reconnect", said[0]["text"])

    def test_an_answer_never_promises_later_when_waiting_does_not_help(self):
        self.configure()
        thread = self.thread(DM)
        for i, (state, command) in enumerate((("auth_required", "hermes max-messenger login"),
                                              ("disconnected", "hermes max-messenger reconnect"),
                                              ("reconnecting", None))):
            self.away(state)
            self.say("Буду в 18", thread=thread, message_id=100 + i)
            text = self.answers(100 + i)[0]["text"]
            self.assertIn("Не отправлено", text)
            self.assertEqual("позже" in text, command is None, text)
            self.assertIn(command or "сейчас не подключён", text)
        self.assertEqual(self.max.sent, [])


class LiteralTest(DmCase):
    def test_signs_of_markup_reach_max_as_they_were_written(self):
        self.configure()
        for i, text in enumerate(("размер 5*6*7", "# 1 в списке", "> цитата", "__init__ и `код`", "[а](б)")):
            self.say(text, message_id=100 + i)
            self.assertEqual([m["text"] for m in self.max.store.values()][-1], text)
            self.assertEqual([m["elements"] for m in self.max.store.values()][-1], [])
        self.wire.files["f"] = (b"PDF", "documents/f.pdf")
        self.say("чек *5*", message_id=200, file={"kind": "document", "file_id": "f", "size": 3})
        self.assertEqual([m["text"] for m in self.max.store.values()][-1], "чек *5*")
        self.assertEqual({r["emoji"] for r in self.wire.reactions}, {"👍"}, "each read back the same")
        self.assertEqual(len(self.wire.reactions), 6)


class LayoutTest(DmCase):
    def test_the_old_operation_does_not_take_a_direct_chat_and_the_new_one_does_not_take_a_group(self):
        answer = self.go(self.bridge.configure({"enabled": True, "chat_id": TG_DM, "thread_id": None,
                                                "group_ids": [], "token": TOKEN}))
        self.assertEqual(answer["status"], "invalid_arguments")
        for bad in (dm_settings(chat_id=-1001234567890), dm_settings(thread_id=42)):
            self.assertEqual(self.go(self.bridge.configure_dm(bad))["status"], "invalid_arguments")
        self.assertEqual(self.wire.posts, [])
        self.assertEqual(self.configure()["status"], "ok")

    def test_nothing_ever_goes_to_the_chat_without_a_topic(self):
        self.configure()
        self.max.add(msg(1, GROUP, OTHER, "в группе", t=T0 + 1))
        self.incoming(msg(2, DM, PEER, "привет", t=T0 + 2), msg(3, GROUP, OTHER, "всем", t=T0 + 3))
        self.restart()
        self.max.add(msg(4, DM, PEER, "пока bridge спал", t=T0 + 4))
        self.configure()
        self.assertTrue(self.wire.posts)
        self.assertTrue(all(p["thread_id"] is not None for p in self.wire.posts))


class TopicsTest(DmCase):
    def test_each_max_chat_has_its_own_topic_and_every_post_lands_there(self):
        self.configure()
        self.incoming(msg(1, DM, PEER, "первое", t=T0 + 1), msg(2, GROUP, OTHER, "в группе", t=T0 + 2),
                      msg(3, DM, PEER, "второе", t=T0 + 3))
        dm, group = self.thread(DM), self.thread(GROUP)
        self.assertNotEqual(dm, group)
        self.assertEqual(len(self.wire.topics), 2)
        self.assertEqual([t["name"] for t in self.wire.topics], ["Олег Петров", "👥 Соседи"])
        dm_posts, group_posts = self.posts_in(dm), self.posts_in(group)
        self.assertTrue(dm_posts[0].startswith("Переписка с Олег Петров в MAX."))
        self.assertTrue(dm_posts[1].startswith("📇 Олег Петров"), dm_posts[1])  # the contact card
        self.assertEqual([p.splitlines()[-1] for p in dm_posts[2:]], ["первое", "второе"])
        self.assertTrue(group_posts[0].startswith("Переписка группы «Соседи» в MAX. Всё, что вы напишете здесь, уйдёт в эту группу"), group_posts[0])
        self.assertEqual(group_posts[1].splitlines()[-1], "в группе")

    def test_a_voice_message_goes_to_the_topic_of_its_chat(self):
        self.configure()
        voice = {"type": "AUDIO", "url": "https://cdn.example/v.ogg", "token": "SECRET-TOKEN", "duration": 5000}
        m = msg(1, DM, PEER, "", t=T0 + 1)
        m["attaches"] = [voice]
        self.incoming(m)
        voices = [p for p in self.wire.posts if "voice" in p]
        self.assertEqual([v["thread_id"] for v in voices], [self.thread(DM)])

    def test_the_first_post_comes_first_also_after_a_crash_before_it(self):
        self.bridge.links.add_topic(TG_DM, 555, DM)  # made, then the sidecar died before the first post
        self.configure()
        self.incoming(msg(1, DM, PEER, "после сбоя", t=T0 + 1))
        posts = self.posts_in(555)
        self.assertTrue(posts[0].startswith("Переписка с"), posts)
        self.assertTrue(posts[1].startswith("📇"), posts)  # then the card (0.5.2)
        self.assertEqual(posts[2].splitlines()[-1], "после сбоя")
        self.assertEqual(self.wire.topics, [], "no second topic for the chat")
        self.assertIsNotNone(self.bridge.links.topic_of(TG_DM, DM)["intro_message_id"])

    def test_namesakes_get_topics_that_can_be_told_apart(self):
        self.max.people[NAMESAKE] = user(NAMESAKE, "Олег Петров")
        self.max.chats[NAMESAKE_DM] = chat(NAMESAKE_DM, "DIALOG", [ME, NAMESAKE])
        self.configure()
        names = sorted(t["name"] for t in self.wire.topics)
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names)), 2, names)


class SeedTest(DmCase):
    def setUp(self):
        super().setUp()
        self.max.people[NAMESAKE] = user(NAMESAKE, "Пётр")
        self.max.chats[NAMESAKE_DM] = chat(NAMESAKE_DM, "DIALOG", [ME, NAMESAKE], last=T0 - 13 * DAY)
        self.max.chats[OLD_DM] = chat(OLD_DM, "DIALOG", [ME, OTHER], last=T0 - 15 * DAY)
        for i, cid in enumerate((DM, GROUP, 14, CHANNEL, SAVED)):  # distinct times: MAX pages by time
            self.max.chats[cid]["last_event_time"] = ms(T0 - i)
        self.max.add(msg(1, DM, PEER, "архив", t=T0 - 1))

    def test_turning_on_opens_topics_for_recent_dialogs_only_and_posts_no_archive(self):
        self.max.page_size = 2  # the dialog of 13 days ago is on a later page
        self.configure()
        self.assertEqual(sorted(t["name"] for t in self.wire.topics), ["Олег Петров", "Пётр"])
        self.assertIsNone(self.thread(OLD_DM))
        self.assertIsNone(self.thread(SAVED))
        self.assertIsNone(self.thread(GROUP))
        texts = [p["text"] for p in self.wire.posts]
        self.assertEqual([x.split()[0] for x in texts], ["Переписка", "📇", "Переписка", "📇"], texts)

    def test_a_chat_list_read_only_in_part_is_read_again_with_the_next_settings(self):
        self.max.page_size, listing = 2, self.max.fetch_chats

        async def second_page_fails(marker=None):
            if marker is not None:
                raise ConnectionError("MAX went away")
            return await listing(marker)
        self.max.fetch_chats = second_page_fails
        self.configure()
        self.assertIsNotNone(self.thread(DM), "what the first page gave is opened")
        self.assertIsNone(self.thread(NAMESAKE_DM))
        self.max.fetch_chats = listing
        self.configure()
        self.assertIsNotNone(self.thread(NAMESAKE_DM), "the dialog of the page that failed gets its topic")
        self.assertEqual(len(self.wire.topics), 2)
        listed = len(self.max.calls)
        self.configure()
        self.assertEqual(self.max.calls[listed:], [], "once every topic is open the list is not read again")

    def test_a_bridge_turned_on_before_max_is_connected_opens_the_topics_once_it_is(self):
        self.bridge._conn.state = "starting"
        self.configure()
        self.assertEqual(self.wire.topics, [])
        self.bridge._conn.state = "ready"
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual(sorted(t["name"] for t in self.wire.topics), ["Олег Петров", "Пётр"])
        self.configure()
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertEqual(len(self.wire.topics), 2, "and only once")

    def test_a_hidden_person_gets_no_topic(self):
        self.bridge.links.apply(TG_DM, 1, NAMESAKE, True)
        self.configure()
        self.assertIsNone(self.thread(NAMESAKE_DM))

    def test_turning_on_again_opens_nothing_new(self):
        self.configure()
        self.restart()
        self.configure()
        self.assertEqual(len(self.wire.topics), 2)

    def test_a_message_coming_while_topics_are_opened_does_not_make_a_second_topic(self):
        self.go(self.bridge.configure_dm(dm_settings()))  # seed items queued, not yet done
        self.go(self.bridge.on_message(dict(msg(5, DM, PEER, "пока открываем", t=T0 + 1))))
        self.go(self.bridge.idle())
        self.assertEqual([t["name"] for t in self.wire.topics].count("Олег Петров"), 1)
        self.assertEqual(self.posts_in(self.thread(DM))[-1].splitlines()[-1], "пока открываем")


class CardTest(DmCase):
    """Every dialog topic has a pinned card: the person's full name and their phone number."""

    def card_of(self, max_chat):
        thread = self.thread(max_chat)
        cards = [p for p in self.wire.posts if p["thread_id"] == thread and p["text"].startswith("📇")]
        return cards

    def test_a_dialog_topic_gets_a_pinned_card_with_the_full_name_and_the_phone(self):
        self.max.people[PEER] = {"id": PEER, "phone": 79991234567,
                                 "names": [{"name": None, "first_name": "Олег", "last_name": "Петров"}]}
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1), msg(2, GROUP, OTHER, "в группе", t=T0 + 2))
        (card,) = self.card_of(DM)
        self.assertEqual(card["text"], "📇 Олег Петров\n📞 +79991234567")
        self.assertEqual(self.wire.pins, [(TG_DM, card["message_id"], True)], "pinned, without a notification")
        self.assertEqual(self.card_of(GROUP), [], "a group has no card")
        posts = self.posts_in(self.thread(DM))
        self.assertTrue(posts[0].startswith("Переписка с") and posts[1].startswith("📇"), posts)

    def test_two_different_names_are_both_on_the_card(self):
        self.max.people[PEER] = {"id": PEER, "phone": 79991234567, "names": [
            {"name": "Олег Петров", "first_name": "Олег", "last_name": "Петров"},
            {"name": "Oleg P.", "first_name": "Oleg", "last_name": "P."}]}
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1))
        (card,) = self.card_of(DM)
        self.assertEqual(card["text"].splitlines()[0], "📇 Олег Петров (также: Oleg P.)")

    def test_no_number_from_max_says_so_and_no_number_setting_shows_none(self):
        self.max.people[PEER] = {"id": PEER, "phone": None, "names": [{"name": "Олег Петров"}]}
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1))
        self.assertEqual(self.card_of(DM)[0]["text"], "📇 Олег Петров\n📞 MAX не показывает номер")
        self.max.people[OTHER] = {"id": OTHER, "phone": 79990000000, "names": [{"name": "Пётр"}]}
        self.max.chats[NAMESAKE_DM] = chat(NAMESAKE_DM, "DIALOG", [ME, OTHER], last=T0)
        self.configure(contact_phone=False)
        self.incoming(msg(5, NAMESAKE_DM, OTHER, "привет", t=T0 + 5))
        self.assertEqual(self.card_of(NAMESAKE_DM)[0]["text"], "📇 Пётр")

    def test_the_profile_link_with_the_nickname_is_on_the_card_when_max_gives_it(self):
        self.max.people[PEER] = {"id": PEER, "phone": None, "link": "https://max.example/oleg_p",
                                 "names": [{"name": "Олег Петров"}]}
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1))
        self.assertEqual(self.card_of(DM)[0]["text"],
                         "📇 Олег Петров\n📞 MAX не показывает номер\n🔗 https://max.example/oleg_p")

    def test_a_card_telegram_does_not_pin_stays_and_the_bridge_goes_on(self):
        self.wire.pin_errors.append(contract.TelegramError(400))
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "первое", t=T0 + 1), msg(2, DM, PEER, "второе", t=T0 + 2))
        self.assertEqual(len(self.card_of(DM)), 1)
        self.assertEqual(self.wire.pins, [])
        self.assertEqual([p.splitlines()[-1] for p in self.posts_in(self.thread(DM))[2:]], ["первое", "второе"])
        self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_a_card_telegram_did_not_take_comes_once_and_before_the_messages(self):
        self.bridge.links.add_topic(TG_DM, 555, DM)
        self.bridge.links.set_intro(TG_DM, 555, 77)
        self.bridge.links.put("seeded", str(TG_DM))
        self.wire.errors.append(contract.TelegramError(500))  # Telegram away for the card
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "после сбоя", t=T0 + 1))
        posts = self.posts_in(555)
        self.assertEqual([x.split()[0] for x in posts], ["📇", "👤"], posts)

    def test_a_card_waits_while_max_does_not_answer_and_never_goes_out_without_the_name(self):
        plain_users, slow = self.max.users, [True]

        async def users(ids):
            if slow[0]:
                raise TimeoutError("MAX slow")
            return await plain_users(ids)
        self.max.users = users
        self.configure(contact_phone=True)
        self.incoming(msg(1, DM, PEER, "первое", t=T0 + 1))  # MAX does not answer about people meanwhile
        slow[0] = False
        self.assertEqual(self.card_of(DM), [], "no card without the name")
        self.assertEqual(self.posts_in(self.thread(DM))[-1].splitlines()[-1], "первое", "the message is not held")
        self.incoming(msg(2, DM, PEER, "второе", t=T0 + 2))
        (card,) = self.card_of(DM)
        self.assertTrue(card["text"].startswith("📇 Олег Петров"), card["text"])

    def test_topics_opened_before_cards_existed_get_one_card_each(self):
        self.bridge.links.add_topic(TG_DM, 555, DM)  # a topic of 0.5.0: intro, no card
        self.bridge.links.set_intro(TG_DM, 555, 77)
        self.bridge.links.put("seeded", str(TG_DM))
        self.configure(contact_phone=True)
        self.assertEqual(len(self.card_of(DM)), 1)
        self.assertEqual(len(self.wire.pins), 1)
        self.configure(contact_phone=True)
        self.restart()
        self.configure(contact_phone=True)
        self.assertEqual(len(self.card_of(DM)), 1, "never a second card")

    def test_the_log_has_no_name_and_no_number(self):
        self.max.people[PEER] = {"id": PEER, "phone": 79991234567, "names": [{"name": "Олег Петров"}]}
        with self.assertLogs("max_messenger.sidecar.bridge", level="DEBUG") as logs:
            self.configure(contact_phone=True)
            self.incoming(msg(1, DM, PEER, "привет", t=T0 + 1))
        text = "\n".join(logs.output)
        self.assertNotIn("Олег", text)
        self.assertNotIn("7999123", text)


class TroubleTest(DmCase):
    def test_a_topic_telegram_refuses_is_made_again_and_the_post_repeated(self):
        self.configure()
        old = self.thread(DM)
        self.wire.dead[old] = 1
        self.incoming(msg(1, DM, PEER, "в удалённую ветку", t=T0 + 1))
        new = self.thread(DM)
        self.assertNotEqual(new, old)
        self.assertEqual(self.bridge.links.chat_of(TG_DM, old), {"max_chat_id": DM, "current": False})
        self.assertEqual(self.posts_in(new)[-1].splitlines()[-1], "в удалённую ветку")
        self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_a_chat_whose_new_topic_fails_too_waits_without_holding_other_chats(self):
        self.configure()
        self.restart()
        self.wire.dead[self.thread(DM)] = 1
        self.wire.dead[self.wire.next_thread + 1] = 1  # the topic made again refuses once too
        for m in (msg(1, DM, PEER, "А1", t=T0 + 1), msg(2, DM, PEER, "А2", t=T0 + 2), msg(3, GROUP, OTHER, "Б1", t=T0 + 3)):
            self.max.add(m)
        self.configure()  # the catch-up queues all three at once
        texts = [p["text"].splitlines()[-1] for p in self.wire.posts]
        self.assertLess(texts.index("Б1"), texts.index("А1"), "the other chat did not wait")
        self.assertLess(texts.index("А1"), texts.index("А2"))
        self.assertGreaterEqual(max(self.clock.slept), 600, "the chat waited before its retry")

    def test_a_deferred_chat_is_counted_in_the_state(self):
        self.configure()
        self.wire.dead[self.thread(DM)] = 1
        self.wire.dead[self.wire.next_thread + 1] = 10 ** 6
        self.go(self.bridge.on_message(dict(msg(1, DM, PEER, "А1", t=T0 + 1))))
        for _ in range(50):
            self.go(asyncio.sleep(0))
            if self.bridge.state().get("deferred"):
                break
        self.assertEqual(self.bridge.state()["deferred"], 1)

    def test_a_topic_that_cannot_be_made_twice_defers_the_chat_and_three_chats_stop_the_bridge(self):
        self.max.chats.pop(DM)
        self.configure()
        for i, cid in enumerate((21, 22)):
            self.max.chats[cid] = chat(cid, "CHAT", [ME, OTHER], title=f"Группа {i}")
        for i, cid in enumerate((GROUP, 21, 22)):
            self.max.add(msg(10 + i, cid, OTHER, f"т{i}", t=T0 + 1 + i))
        self.restart()
        self.wire.topic_errors = [contract.TelegramError(400)] * 6
        self.configure(group_ids=[GROUP, 21, 22])
        self.assertEqual(self.bridge.state()["telegram"], "refused")
        self.assertEqual(self.wire.topics, [])
        self.assertEqual(self.wire.posts, [])

    def test_a_bad_token_stops_the_bridge(self):
        self.configure()
        self.wire.errors = [contract.TelegramError(401)]
        self.incoming(msg(1, DM, PEER, "текст", t=T0 + 1))
        self.assertEqual(self.bridge.state()["telegram"], "refused")
        self.assertEqual(self.thread(DM) is not None, True)

    def test_telegram_asking_to_wait_pauses(self):
        self.configure()
        self.wire.topic_errors = [contract.TelegramError(429, retry_after=17)]
        self.incoming(msg(1, GROUP, OTHER, "в группе", t=T0 + 1))
        self.assertIn(17, self.clock.slept)
        self.assertIsNotNone(self.thread(GROUP))


class CatchUpTest(DmCase):
    def test_after_a_gap_messages_go_to_their_topics_and_a_long_one_says_so(self):
        self.configure()
        self.bridge._history = 3
        self.restart()
        self.bridge._history = 3
        for i in range(5):
            self.max.add(msg(20 + i, DM, PEER, f"д{i}", t=T0 + 10 + i))
        self.max.add(msg(30, GROUP, OTHER, "г", t=T0 + 20))
        self.configure()
        dm_posts = self.posts_in(self.thread(DM))
        self.assertIn("Показаны последние 3 сообщ", "\n".join(dm_posts))
        self.assertEqual([p.splitlines()[-1] for p in dm_posts[-3:]], ["д2", "д3", "д4"])
        self.assertEqual(self.posts_in(self.thread(GROUP))[-1].splitlines()[-1], "г")
        self.assertFalse(any("Показаны" in p for p in self.posts_in(self.thread(GROUP))))


class SayTest(DmCase):
    def setUp(self):
        super().setUp()
        self.configure()
        self.incoming(msg(1, DM, PEER, "Когда?", t=T0 + 1), msg(2, GROUP, OTHER, "Всем привет", t=T0 + 2))
        self.post_dm = [p for p in self.wire.posts if p["text"].endswith("Когда?")][0]["message_id"]
        self.post_group = [p for p in self.wire.posts if p["text"].endswith("Всем привет")][0]["message_id"]

    def test_text_goes_to_the_max_chat_of_the_topic_once(self):
        self.assertEqual(self.say("Буду в 18")["status"], "accepted")
        self.assertEqual(self.say("Буду в 18")["status"], "duplicate")
        self.assertEqual(self.max.sent, [(DM, "Буду в 18", None, None)])
        self.assertEqual(self.wire.reactions[-1]["message_id"], SAY_ID)

    def test_a_reply_to_a_post_of_this_chat_is_a_reply_in_max(self):
        self.say("Да", reply_to=self.post_dm)
        self.assertEqual(self.max.sent[0][:3], (DM, "Да", 1))

    def test_a_quote_of_another_chat_sends_nothing(self):
        self.assertEqual(self.say("Да", reply_to=self.post_group)["status"], "refused")
        self.assertEqual(self.max.sent, [])
        self.assertEqual([a["thread_id"] for a in self.answers()], [self.thread(DM)])

    def test_a_topic_the_bridge_left_or_does_not_know_sends_nothing(self):
        self.bridge.links.add_topic(TG_DM, 999, DM)  # the old topic is no longer current
        old = [r for r in (self.bridge.links.chat_of(TG_DM, t) for t in (999,))]
        self.assertTrue(old[0]["current"])
        self.bridge.links.add_topic(TG_DM, 1000, DM)
        self.assertEqual(self.say(thread=999)["status"], "not_a_bridge_thread")
        self.assertEqual(self.say(thread=4242, message_id=SAY_ID + 1)["status"], "not_a_bridge_thread")
        self.assertEqual(self.max.sent, [])

    def test_a_photo_goes_with_its_caption_and_counts_as_checked_only_with_the_attachment(self):
        self.wire.files["ph"] = (b"\xff\xd8jpeg", "photos/file_1.jpg")
        self.say("Чек", file={"kind": "photo", "file_id": "ph", "size": 6})
        self.assertEqual(self.max.sent, [(DM, "Чек", None, "photo")])
        self.assertEqual(self.max.attachments[0]["data"], b"\xff\xd8jpeg")
        self.assertEqual(self.journal()[-1]["state"], "sent_verified")
        self.max.drop_attachment = True
        self.say("Чек 2", message_id=SAY_ID + 1, file={"kind": "photo", "file_id": "ph", "size": 6})
        self.assertEqual(self.journal()[-1]["state"], "sent_unverified")

    def test_a_voice_message_goes_as_voice_with_its_length(self):
        self.wire.files["vo"] = (ogg(7), "voice/file_2.oga")
        self.say("", file={"kind": "voice", "file_id": "vo", "size": 52})
        self.assertEqual(self.max.sent[0][3], "voice")
        self.assertEqual(self.max.attachments[0]["duration"], 7)
        self.assertEqual(self.journal()[-1]["state"], "sent_verified")

    def test_a_file_too_big_is_not_sent_and_said_so(self):
        self.say("", file={"kind": "document", "file_id": "big", "size": 21 * 1024 * 1024})
        self.assertEqual(self.max.sent, [])
        self.assertIn("20 МБ", self.answers()[-1]["text"])
        self.assertEqual(self.answers()[-1]["thread_id"], self.thread(DM))

    def test_a_file_that_did_not_come_or_did_not_upload_is_not_sent_and_may_be_sent_again(self):
        self.say("", file={"kind": "document", "file_id": "gone", "size": 10})
        self.assertEqual(self.journal()[-1]["state"], "failed_before_send")
        self.wire.files["doc"] = (b"%PDF", "documents/file_3.pdf")
        self.max.upload_error = contract.NotUploaded()
        self.say("", message_id=SAY_ID + 1, file={"kind": "document", "file_id": "doc", "size": 4})
        self.assertEqual(self.journal()[-1]["state"], "failed_before_send")
        self.assertEqual(self.journal()[-1]["reason"], "file_failed")
        self.assertTrue(all(a["thread_id"] == self.thread(DM) for a in self.answers(SAY_ID + 1)))

    def test_a_line_with_an_exclamation_mark_or_an_empty_message_does_not_go(self):
        self.assertEqual(self.say("Да\n!скрыть")["status"], "refused")
        self.assertEqual(self.say("  ", message_id=SAY_ID + 1)["status"], "refused")
        self.assertEqual(self.max.sent, [])

    def test_the_outcome_after_a_restart_lands_in_the_topic(self):
        self.max.send_delay = 30  # MAX hangs: the restart cuts the send
        self.say(wait=False)
        self.restart()
        self.configure()
        self.assertTrue(self.answers())
        self.assertTrue(all(a["thread_id"] == self.thread(DM) for a in self.answers()))

    def test_the_answer_to_a_command_lands_in_the_topic(self):
        answer = self.go(self.bridge.command({"tg_chat_id": TG_DM, "thread_id": self.thread(DM),
                                              "tg_message_id": SAY_ID, "reply_to": self.post_dm,
                                              "command": "hide", "block": False}))
        self.go(self.bridge.idle())
        self.assertEqual(answer["status"], "done")
        self.assertEqual([a["thread_id"] for a in self.answers()], [self.thread(DM)])

    def test_a_bridge_without_the_direct_chat_settings_is_not_ready(self):
        self.go(self.bridge.configure_dm({"enabled": False}))
        self.assertEqual(self.say()["status"], "bridge_not_ready")


class LogTest(DmCase):
    def test_the_log_has_no_names_texts_or_file_ids(self):
        with self.assertLogs("max_messenger.sidecar", level="DEBUG") as logs:
            logging.getLogger("max_messenger.sidecar").info("start")
            self.configure()
            self.incoming(msg(1, DM, PEER, "секретный текст", t=T0 + 1))
            self.wire.files["file-id-secret"] = (b"x", "documents/a.pdf")
            self.say("ответ-секрет", file={"kind": "document", "file_id": "file-id-secret", "size": 1})
        joined = "\n".join(logs.output)
        for secret in ("Олег", "Петров", "секретный текст", "ответ-секрет", "file-id-secret", TOKEN, "Соседи"):
            self.assertNotIn(secret, joined)


if __name__ == "__main__":
    unittest.main()


class PluginSyncTest(unittest.TestCase):
    """The plugin hands the settings of a direct chat over by the new operation, without a topic, so a
    sidecar of 0.4 (which does not know it) never posts into a direct chat."""

    def test_a_direct_chat_goes_by_bridge_configure_dm(self):
        from _helpers import plugin_module
        plugin_bridge = plugin_module("bridge")
        made = []
        node = {"enabled": True, "chat_id": str(TG_DM), "thread_id": "", "group_ids": [GROUP]}
        sync = plugin_bridge.Sync(lambda: Path("/nonexistent"), lambda key, default=None: {"bridge": node}.get(key, default),
                                  get_secret=lambda name: TOKEN,
                                  call=lambda d, op, args, timeout: made.append((op, dict(args))) or {"status": "ok"})
        sync.run()
        self.assertEqual(made, [("bridge_configure_dm", {"enabled": True, "chat_id": TG_DM, "group_ids": [GROUP],
                                                         "contact_phone": False, "token": TOKEN})])

    def test_a_group_still_goes_by_bridge_configure(self):
        from _helpers import plugin_module
        plugin_bridge = plugin_module("bridge")
        made = []
        node = {"enabled": True, "chat_id": "-1001234567890", "thread_id": "42", "group_ids": []}
        sync = plugin_bridge.Sync(lambda: Path("/nonexistent"), lambda key, default=None: {"bridge": node}.get(key, default),
                                  get_secret=lambda name: TOKEN,
                                  call=lambda d, op, args, timeout: made.append((op, dict(args))) or {"status": "ok"})
        sync.run()
        self.assertEqual(made[0][0], "bridge_configure")
        self.assertEqual(made[0][1]["thread_id"], 42)


class MainWiringTest(unittest.TestCase):
    @unittest.skipUnless(__import__("_helpers").POSIX, "sidecar.main needs fcntl")
    def test_the_sidecar_takes_the_new_operations(self):
        main = sidecar_module("main")
        protocol = sidecar_module("protocol")
        with tempfile.TemporaryDirectory() as tmp:
            async def go():
                dispatcher = main.make_dispatcher(Path(tmp))
                try:
                    say = await dispatcher.handle(protocol.request("bridge_say", {
                        "tg_chat_id": TG_DM, "thread_id": 1, "tg_message_id": 2, "text": "x", "reply_to": None,
                        "file": None}, timeout=5))
                    off = await dispatcher.handle(protocol.request("bridge_configure_dm", {"enabled": False}, timeout=5))
                    return say, off
                finally:
                    await dispatcher.aclose()
            say, off = asyncio.run(go())
        self.assertEqual(say["status"], "bridge_not_ready")
        self.assertEqual(off["status"], "ok")


class ReviewFixesTest(DmCase):
    """Found by a code review of 0.5.0: a waiting chat must not hold a new one, a namesake is told apart
    after a restart too, and a topic deleted twice does not keep a chat waiting for ever."""

    def test_a_new_chat_is_posted_at_once_while_another_waits_for_its_topic(self):
        # real sleep: fake time would hide a pump asleep for the whole 600 s
        self.loop.run_until_complete(self.bridge.close())
        self.bridge = bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"),
            telegram_factory=lambda token: DmTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=asyncio.sleep, fetch_media=self.fetch)

        async def scenario():
            await self.bridge.configure_dm(dm_settings())
            await asyncio.wait_for(self.bridge.idle(), 5)
            self.wire.dead[self.thread(DM)] = 1
            self.wire.dead[self.wire.next_thread + 1] = 1  # the new topic refuses too: the chat waits
            self.max.add(msg(1, DM, PEER, "А1", t=T0 + 1))
            await self.bridge.on_message(dict(msg(1, DM, PEER, "А1", t=T0 + 1)))
            for _ in range(400):
                if self.bridge.state()["deferred"]:
                    break
                await asyncio.sleep(0.005)
            self.assertEqual(self.bridge.state()["deferred"], 1)
            await asyncio.sleep(0.05)  # the pump is asleep now, waiting for the chat
            self.max.add(msg(2, GROUP, OTHER, "Б1", t=T0 + 2))
            await self.bridge.on_message(dict(msg(2, GROUP, OTHER, "Б1", t=T0 + 2)))
            for _ in range(400):
                if any(p["text"].endswith("Б1") for p in self.wire.posts):
                    return True
                await asyncio.sleep(0.005)
            return False
        self.assertTrue(self.go(scenario()), "the message of the other chat waited for the deferred one")

    def test_a_namesake_after_a_restart_gets_a_topic_told_apart(self):
        self.max.people[NAMESAKE] = user(NAMESAKE, "Олег Петров")
        self.max.chats[NAMESAKE_DM] = chat(NAMESAKE_DM, "DIALOG", [ME, NAMESAKE], last=T0 - 30 * DAY)
        self.configure()
        self.assertEqual([t["name"] for t in self.wire.topics], ["Олег Петров"])
        self.restart()
        self.configure()
        self.incoming(msg(1, NAMESAKE_DM, NAMESAKE, "привет", t=T0 + 1))
        names = [t["name"] for t in self.wire.topics]
        self.assertEqual(len(names), 2)
        self.assertNotEqual(names[1], "Олег Петров")
        self.assertTrue(names[1].startswith("Олег Петров"), names)

    def test_a_topic_deleted_twice_is_made_again_after_the_wait(self):
        self.configure()
        self.restart()
        self.wire.dead[self.thread(DM)] = 1
        self.wire.dead[self.wire.next_thread + 1] = 10 ** 6  # the topic made again is deleted too
        for m in (msg(1, DM, PEER, "А1", t=T0 + 1), msg(2, DM, PEER, "А2", t=T0 + 2)):
            self.max.add(m)
        self.go(self.bridge.configure_dm(dm_settings()))
        try:
            self.go(asyncio.wait_for(self.bridge.idle(), 5))
        except asyncio.TimeoutError:
            pass  # checked below: the chat never got a working topic
        texts = [p["text"].splitlines()[-1] for p in self.wire.posts if p["thread_id"] == self.thread(DM)]
        self.assertEqual(texts[-2:], ["А1", "А2"], "the chat got no working topic")
        self.assertEqual(len(self.wire.topics), 3, "one topic at start, then one per wait: no endless making")
