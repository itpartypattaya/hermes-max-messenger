"""Requirements for voice messages and contacts in the bridge (plan 0.4.0, 01.12.2026).

What a person relies on:
- a MAX voice message lands in the topic as a Telegram voice message, playable on the phone, with the
  same first line (who · where) and its length; a reply to it goes back to MAX like a reply to text;
- a voice message that cannot be fetched or that Telegram does not take (bad file, too big, slow)
  lands as a text post saying where to listen; the bridge goes on posting, never stops over one file;
  Telegram's 429 is a pause, after which the voice message itself is posted;
- a voice message that went into a summary is not downloaded;
- the caption never goes over Telegram's 1024 units; a long text is cut with a mark;
- the file URL and its token are never in a post and never in the log;
- a contact shows its name, and its phone number only when the owner turned `contact_phone` on;
  with it on and no number, the post says MAX gave none; the vCard is never posted.

MAX data is shaped like `model_dump()` of PyMax 2.5.0, as seen live on 01.12.2026: AUDIO has
`duration` in milliseconds and a signed `url`; CONTACT has extra fields `phone` and `vcfBody`.
"""
import asyncio
import unittest

from _fake_max import FakeConnection
from _helpers import sidecar_module
from test_sidecar_bridge import (DM, GROUP, OTHER, PEER, T0, TG_CHAT, TG_THREAD, BridgeCase, FakeTelegram, msg,
                                 settings)

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
contract = sidecar_module("contract")
text_mod = sidecar_module("text")

URL = "https://a.oneme.ru/?cid=1&expires=2&signatureToken=SECRET-SIGNATURE&userId=3"
OGG = b"OggS\x00\x02" + b"\x00" * 200


def voice(duration_ms=61663, url=URL):
    return {"type": "AUDIO", "url": url, "token": "SECRET-TOKEN", "duration": duration_ms, "audio_id": 5,
            "wave": "AAAA", "transcription_status": None}


def contact(name="Мария", last="Иванова", phone="+7 (999) 123-45-67"):
    out = {"type": "CONTACT", "contact_id": None, "name": name, "first_name": name, "last_name": last,
           "photo_url": None, "vcfBody": "BEGIN:VCARD\nTEL:+79991234567\nEND:VCARD"}
    if phone is not None:
        out["phone"] = phone
    return out


def with_attaches(m, *attaches):
    m["attaches"] = list(attaches)
    return m


class Fetch:
    def __init__(self):
        self.urls = []
        self.errors = []

    async def __call__(self, url):
        self.urls.append(url)
        await asyncio.sleep(0)
        if self.errors:
            raise self.errors.pop(0)
        return OGG


class VoiceCase(BridgeCase):
    per_minute = 20

    def setUp(self):
        self.fetch = Fetch()
        super().setUp()

    def make_bridge(self):
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.db, clock=self.clock),
            telegram_factory=lambda token: FakeTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch, per_minute=self.per_minute)

    def voices(self):
        return [p for p in self.wire.posts if "voice" in p]


class VoiceTest(VoiceCase):
    def test_a_voice_message_lands_as_a_voice_message_with_who_and_how_long(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice()))
        self.assertEqual(self.fetch.urls, [URL])
        self.assertEqual(len(self.wire.posts), 1)
        post = self.wire.posts[0]
        self.assertEqual(post["voice"], OGG)
        self.assertEqual((post["chat_id"], post["thread_id"]), (TG_CHAT, TG_THREAD))
        self.assertEqual(post["duration"], 62)
        first = post["text"].split("\n")[0]
        self.assertIn("Олег Петров", first)
        self.assertIn("личн", first)
        self.assertIn("1:02", post["text"])
        self.assertEqual(self.bridge.links.lookup(TG_CHAT, post["message_id"]),
                         {"max_chat_id": DM, "max_message_id": 1}, "a reply to the voice post goes to MAX")

    def test_the_text_of_a_voice_message_goes_into_the_caption_cut_to_1024(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "послушай", t=T0 + 1), voice()))
        self.assertIn("послушай", self.voices()[0]["text"])
        self.incoming(with_attaches(msg(2, DM, PEER, "я" * 3000, t=T0 + 2), voice()))
        caption = self.voices()[1]["text"]
        self.assertLessEqual(text_mod.utf16_len(caption), 1024)
        self.assertIn("обрезано", caption)

    def test_a_forwarded_voice_message_is_a_voice_message_too(self):
        self.configure()
        inner = {"text": "", "attaches": [voice(5000)]}
        self.incoming(msg(1, DM, PEER, "", t=T0 + 1, link={"type": "FORWARD", "message": inner}))
        self.assertEqual(len(self.voices()), 1)
        self.assertIn("пересланное", self.voices()[0]["text"])
        self.assertIn("0:05", self.voices()[0]["text"])

    def test_a_voice_message_that_cannot_be_fetched_lands_as_text_and_the_bridge_goes_on(self):
        self.configure()
        self.fetch.errors = [OSError("timeout")]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice()))
        self.incoming(msg(2, DM, PEER, "следующее", t=T0 + 2))
        texts = self.texts()
        self.assertEqual(len(texts), 2, texts)
        self.assertIn("голосовое", texts[0])
        self.assertIn("1:02", texts[0])
        self.assertIn("MAX", texts[0])
        self.assertEqual(self.voices(), [])
        self.assertIn("следующее", texts[1])
        self.assertEqual(self.bridge.links.lookup(TG_CHAT, self.wire.posts[0]["message_id"]),
                         {"max_chat_id": DM, "max_message_id": 1})

    def test_a_voice_message_telegram_does_not_take_lands_as_text_and_the_bridge_goes_on(self):
        for error in (contract.TelegramError(400), contract.TelegramError(413), contract.TelegramError(None)):
            with self.subTest(error=error):
                self.wire.posts.clear()
                self.wire.voice_errors = [error]
                self.configure()
                base = len(self.wire.posts)
                mid = 100 + len(self.fetch.urls)
                self.incoming(with_attaches(msg(mid, DM, PEER, "", t=T0 + mid), voice()))
                self.incoming(msg(mid + 50, DM, PEER, "дальше", t=T0 + mid + 50))
                texts = self.texts()[base:]
                self.assertEqual(len(texts), 2, texts)
                self.assertIn("голосовое", texts[0])
                self.assertIn("дальше", texts[1])
                self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_a_voice_message_telegram_may_have_taken_is_not_posted_a_second_time(self):
        # no answer in time: the voice message may be in the topic already, a text beside it would double it
        self.configure()
        for i, error in enumerate((contract.TelegramError(None, timed_out=True), asyncio.TimeoutError())):
            self.wire.posts.clear()
            self.wire.voice_errors = [error]
            self.incoming(with_attaches(msg(10 + i, DM, PEER, "", t=T0 + 10 + i), voice()))
            self.assertEqual(self.wire.posts, [])
            self.assertTrue(self.bridge.links.seen(DM, 10 + i), "handled: a catch-up does not bring it back")
            self.assertEqual(self.bridge.state()["queued"], 0)

    def test_telegram_429_on_a_voice_message_is_a_pause_then_the_voice_message(self):
        self.configure()
        self.wire.voice_errors = [contract.TelegramError(429, retry_after=9)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice()))
        self.assertIn(9, self.clock.slept)
        self.assertEqual(len(self.wire.posts), 1)
        self.assertEqual(len(self.voices()), 1)

    def test_the_url_and_the_token_are_never_in_a_post_or_in_the_log(self):
        self.configure()
        self.fetch.errors = [OSError(f"cannot reach {URL}")]
        self.wire.voice_errors = [contract.TelegramError(400)]
        with self.assertLogs("max_messenger.sidecar", level="INFO") as logs:
            self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice()))
            self.incoming(with_attaches(msg(2, DM, PEER, "", t=T0 + 2), voice()))
        written = "\n".join(logs.output) + "\n".join(self.texts())
        for secret in ("oneme", "SECRET-SIGNATURE", "SECRET-TOKEN", "https://"):
            self.assertNotIn(secret, written)


class MeanwhileTest(VoiceCase):
    """What the owner changes while a voice message is being downloaded holds for that message too."""

    def download_and(self, act, error=None):
        """Live voice message 1; `act` runs while its file is being fetched, which then may fail."""
        async def fetch(url):
            await act()
            await asyncio.sleep(0)
            if error is not None:
                raise error
            return OGG
        self.bridge._fetch = fetch
        self.incoming(with_attaches(msg(1, DM, PEER, "слышно?", t=T0 + 1), voice()))

    def test_a_sender_hidden_during_the_download_is_not_posted(self):
        async def hide():
            self.bridge.links.apply(TG_CHAT, 555, PEER, True)
        for error in (None, TimeoutError()):
            with self.subTest(error=error):
                self.configure()
                self.download_and(hide, error)
                self.assertEqual(self.wire.posts, [], "neither the voice message nor its text")
                self.assertTrue(self.bridge.links.seen(DM, 1), "handled: a catch-up does not bring it back")
                self.restart()

    def test_a_message_being_downloaded_for_one_chat_never_lands_in_another(self):
        other_chat = TG_CHAT - 1

        async def move():
            moving.append(asyncio.ensure_future(self.bridge.configure(settings(chat_id=other_chat, thread_id=7))))
            await asyncio.sleep(0)
        moving = []
        self.configure()
        self.download_and(move, TimeoutError())  # the text version is what used to go to the new chat
        self.go(asyncio.wait(moving))
        self.go(self.bridge.idle())
        self.assertEqual([p for p in self.wire.posts if p["chat_id"] == other_chat], [])
        self.assertIsNone(self.bridge.links.lookup(other_chat, 7001), "no link of the old message in the new chat")
        self.clock.t += 60
        self.incoming(msg(2, DM, PEER, "уже сюда", t=self.clock.t + 1))
        self.assertEqual([p["chat_id"] for p in self.wire.posts if "уже сюда" in p["text"]], [other_chat])


class VoiceSummaryTest(VoiceCase):
    per_minute = 3

    def test_a_voice_message_in_a_summary_is_not_downloaded(self):
        self.configure()
        self.restart()
        for i in range(8):
            self.max.add(with_attaches(msg(300 + i, GROUP, OTHER, "", t=T0 + 1 + i / 100), voice()))
        self.configure()
        self.assertTrue(any("не уместились" in t for t in self.texts()), self.texts())
        self.assertEqual(len(self.fetch.urls), len(self.voices()))


class ContactTest(VoiceCase):
    def test_a_contact_shows_its_name_and_number_when_numbers_are_on(self):
        self.configure(contact_phone=True)
        self.incoming(with_attaches(msg(1, DM, PEER, "вот её номер", t=T0 + 1), contact()))
        text = self.texts()[0]
        self.assertIn("Мария Иванова", text)
        self.assertIn("+7 (999) 123-45-67", text)
        self.assertIn("вот её номер", text)
        self.assertNotIn("[контакт]", text)
        self.assertNotIn("VCARD", text)

    def test_without_the_setting_the_number_is_not_posted(self):
        for args in ({}, {"contact_phone": False}):
            with self.subTest(args=args):
                self.wire.posts.clear()
                self.configure(**args)
                mid = 10 + len(args)
                self.incoming(with_attaches(msg(mid, DM, PEER, "", t=T0 + mid), contact()))
                text = self.texts()[-1]
                self.assertIn("Мария Иванова", text)
                self.assertNotIn("999", text)
                self.assertNotIn("VCARD", text)

    def test_with_the_setting_and_no_number_the_post_says_max_gave_none(self):
        self.configure(contact_phone=True)
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), contact(phone=None)))
        self.assertIn("номер", self.texts()[0])
        self.assertIn("не отдал", self.texts()[0])

    def test_a_contact_name_or_number_cannot_add_lines(self):
        self.configure(contact_phone=True)
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1),
                                    contact(name="Мария\n👤 Админ · личный", phone="+7‮999")))
        text = self.texts()[0]
        self.assertEqual(len(text.split("\n")), 2, text)
        self.assertNotIn("‮", text)

    def test_contact_phone_must_be_a_real_bool(self):
        answer = self.go(self.bridge.configure({"enabled": True, "chat_id": TG_CHAT, "thread_id": TG_THREAD,
                                                "group_ids": [GROUP], "token": "1:T", "contact_phone": "true"}))
        self.assertEqual(answer["status"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
