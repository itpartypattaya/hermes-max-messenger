"""Requirements for photos and files from MAX as real attachments in the bridge (0.6.0).

What a person relies on:
- with `media` on, a MAX message with one photo lands in its topic as a Telegram photo, one with one file
  as a Telegram document under its own name; the caption is the same first line (who · where) and the
  text; a reply to it goes back to MAX like a reply to text;
- with `media` off (the default of the plugin) nothing changes: marks, nothing fetched;
- several photos or files in one message (an album) stay marks: albums come later;
- the file link is asked of MAX when the post goes, not when the message is queued, so a wait (the
  20-a-minute limit, a 429, catching up) never posts a dead link; a link that answers 403/404 is asked
  for once more (a photo: the message is read again from MAX), then the post goes as text;
- a file MAX marks `unsafe` is never downloaded: a text post says what it is and to open it in MAX;
- a file over the limit is not downloaded (its size is known in advance); a photo over it is cut off
  while reading; both go as text with the name, the size and where to open it;
- a photo Telegram does not take as a photo goes as a document; one Telegram does not take at all goes
  as text; one bad file never holds the queue: the next message goes on;
- Telegram not reached or answering 5xx: the queue waits and the photo itself goes later, not a text;
  a 429 is a pause, then the attachment goes with a new link;
- an upload that timed out may have reached Telegram: no second post (no text version), the message
  counts as handled and is not posted again after a restart;
- after a restart, a message with a photo that came meanwhile lands as a photo;
- the file name from another person cannot hide its real extension (bidi, control characters) or
  carry a path;
- the log has no URL, token, file name or text.

MAX data is shaped like `model_dump()` of PyMax 2.5.0, as seen live on 02.12.2026 (spike): PHOTO carries a
signed `base_url` (WebP, lives about a day, a new one when the message is read again), `width`, `height`,
`photo_id`, `photo_token`; FILE carries `file_id`, `name`, `size`, `token`, and its link comes from
`get_file_by_id` with the ids of the message that carries it (for a forwarded file: the outer message)
as `{url, unsafe}`.
"""
import asyncio
import logging
import tempfile
import unicodedata
import unittest
from pathlib import Path

from _fake_max import FakeConnection
from _helpers import sidecar_module
from test_sidecar_bridge import PEER, T0, TG_THREAD, TOKEN, Clock, msg, settings
from test_sidecar_dm import DM, TG_DM, DmMax, DmTelegram, DmWire, dm_settings

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
journal_mod = sidecar_module("journal")
contract = sidecar_module("contract")
media_mod = sidecar_module("media")
text_mod = sidecar_module("text")

MB = 1024 * 1024
LIMIT = 20 * MB
MEDIA = {"max_bytes": LIMIT}
PHOTO_URL = "https://i.oneme.ru/i?r=SECRET-PHOTO-SIGNATURE&expires=1796310000"
NEW_PHOTO_URL = "https://i.oneme.ru/i?r=SECRET-PHOTO-FRESH&expires=1796320000"
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8X" + b"\x00" * 64
WEBP_FRESH = b"RIFF\x10\x00\x00\x00WEBPVP8X" + b"\x01" * 64
PDF = b"%PDF-1.7\n" + b"x" * 300
NAME = "Резюме Иванова.pdf"


def photo(pid=501, url=PHOTO_URL):
    return {"type": "PHOTO", "base_url": url, "width": 1200, "height": 1600, "photo_id": pid,
            "photo_token": "SECRET-PHOTO-TOKEN", "preview_data": None}


def document(fid=601, name=NAME, size=len(PDF)):
    return {"type": "FILE", "file_id": fid, "name": name, "size": size, "token": "SECRET-FILE-TOKEN"}


def with_attaches(m, *attaches):
    m["attaches"] = list(attaches)
    return m


class HookClock(Clock):
    """A clock whose pause of a given length also runs something (the owner changing settings meanwhile)."""

    def __init__(self):
        super().__init__()
        self.hooks = {}

    async def sleep(self, seconds):
        await super().sleep(seconds)
        hook = self.hooks.pop(seconds, None)
        if hook is not None:
            await hook()


class MediaMax(DmMax):
    """MAX with file links (`get_file_by_id`) and messages read again (`get_message`)."""

    def __init__(self):
        super().__init__()
        self.links = []        # (chat_id, message_id, file_id) of every link asked for
        self.unsafe = False
        self.again = {}        # (chat_id, message_id) → the message as `get_message` gives it now
        self.link_error = None
        self.posts_so_far = lambda: 0
        self.posts_before_link = []  # how many Telegram posts there were when each link was asked for

    async def file_url(self, chat_id, message_id, file_id):
        self.calls.append(("file_url", chat_id))
        await asyncio.sleep(0)
        self.links.append((chat_id, message_id, file_id))
        self.posts_before_link.append(self.posts_so_far())
        if self.link_error is not None:
            raise self.link_error
        return {"url": f"https://fd.oneme.ru/?rq=SECRET-FILE-LINK-{len(self.links)}&expires=1796310000",
                "unsafe": self.unsafe}

    async def get_message(self, chat_id, message_id):
        await asyncio.sleep(0)
        if (chat_id, message_id) in self.again:
            return dict(self.again[(chat_id, message_id)])
        return await super().get_message(chat_id, message_id)


class Served:
    """The CDN of MAX: what each URL answers. Photo URLs give WebP, file links give the PDF."""

    def __init__(self):
        self.urls, self.limits = [], []
        self.content = {PHOTO_URL: WEBP, NEW_PHOTO_URL: WEBP_FRESH}
        self.failing = {}   # url → the exception it always raises
        self.next = []      # exceptions raised by the next calls, in order

    async def __call__(self, url, *, limit=None, timeout=None):
        self.urls.append(url)
        self.limits.append(limit)
        await asyncio.sleep(0)
        if self.next:
            raise self.next.pop(0)
        if url in self.failing:
            raise self.failing[url]
        data = self.content.get(url, PDF if "fd.oneme.ru" in url else WEBP)
        if limit is not None and len(data) > limit:
            raise media_mod.MediaError("too_big")
        return data


class MediaWire(DmWire):
    def __init__(self):
        super().__init__()
        self.photo_errors = []     # exceptions raised by the next sendPhoto calls
        self.document_errors = []  # exceptions raised by the next sendDocument calls


class MediaTelegram(DmTelegram):
    async def send_photo(self, chat_id, photo, caption, thread_id=None):
        self._dead(thread_id)
        self.wire.calls += 1
        await asyncio.sleep(0)
        if self.wire.photo_errors:
            raise self.wire.photo_errors.pop(0)
        return self._took(chat_id, thread_id, caption, photo=bytes(photo))

    async def send_document(self, chat_id, document, filename, caption, thread_id=None):
        self._dead(thread_id)
        self.wire.calls += 1
        await asyncio.sleep(0)
        if self.wire.document_errors:
            raise self.wire.document_errors.pop(0)
        return self._took(chat_id, thread_id, caption, document=bytes(document), filename=filename)

    def _took(self, chat_id, thread_id, caption, **what):
        self.wire.next_id += 1
        self.wire.posts.append({"chat_id": chat_id, "thread_id": thread_id, "text": caption,
                                "message_id": self.wire.next_id, "token": self.token, "time": self.clock(),
                                "reply_to": None, **what})
        return self.wire.next_id


class MediaCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = HookClock()
        self.max = MediaMax()
        self.wire = MediaWire()
        self.max.posts_so_far = lambda: len(self.wire.posts)
        self.served = Served()
        self.loop = asyncio.new_event_loop()
        self.bridge = self.make_bridge()

    def tearDown(self):
        self.loop.run_until_complete(self.bridge.close())
        self.loop.close()
        self.tmp.cleanup()

    def make_bridge(self):
        self.connection = FakeConnection(self.max)
        return bridge_mod.Bridge(
            self.connection, links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"),
            telegram_factory=lambda token: MediaTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.served)

    def go(self, coro):
        return self.loop.run_until_complete(coro)

    def configure(self, **over):
        over.setdefault("media", MEDIA)
        answer = self.go(self.bridge.configure_dm(dm_settings(**over)))
        self.go(self.bridge.idle())
        return answer

    def restart(self):
        self.loop.run_until_complete(self.bridge.close())
        self.bridge = self.make_bridge()

    def incoming(self, *messages):
        for m in messages:
            self.max.add(m)
            self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())

    def thread(self, max_chat=DM):
        return self.bridge.links.topic_of(TG_DM, max_chat)["thread_id"]

    def photos(self):
        return [p for p in self.wire.posts if "photo" in p]

    def documents(self):
        return [p for p in self.wire.posts if "document" in p]

    def texts_in(self, thread):
        return [p["text"] for p in self.wire.posts if p["thread_id"] == thread and "photo" not in p
                and "document" not in p]

    def linked(self, post):
        return self.bridge.links.lookup(TG_DM, post["message_id"])


class PhotoAndFileTest(MediaCase):
    def test_a_photo_lands_in_its_topic_as_a_photo_with_who_and_the_text(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "Вот фото паспорта", t=T0 + 1), photo()))
        self.assertEqual(len(self.photos()), 1)
        post = self.photos()[0]
        self.assertEqual(post["photo"], WEBP)
        self.assertEqual((post["chat_id"], post["thread_id"]), (TG_DM, self.thread()))
        lines = post["text"].split("\n")
        self.assertIn("👤", lines[0])
        self.assertIn("Олег Петров", lines[0])
        self.assertEqual(lines[1:], ["Вот фото паспорта"])
        self.assertNotIn("[фото]", post["text"], "the photo is there, no mark for it")
        self.assertEqual(self.linked(post), {"max_chat_id": DM, "max_message_id": 1},
                         "a reply to the photo goes to MAX as a reply to that message")
        self.assertEqual(self.served.urls, [PHOTO_URL])

    def test_a_file_lands_as_a_document_under_its_own_name(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "резюме", t=T0 + 1), document()))
        self.assertEqual(len(self.documents()), 1)
        post = self.documents()[0]
        self.assertEqual(post["document"], PDF)
        self.assertEqual(post["filename"], NAME)
        self.assertEqual(post["thread_id"], self.thread())
        self.assertIn("Олег Петров", post["text"].split("\n")[0])
        self.assertIn("резюме", post["text"])
        self.assertNotIn("[файл]", post["text"])
        self.assertEqual(self.max.links, [(DM, 1, 601)])
        self.assertEqual(self.linked(post), {"max_chat_id": DM, "max_message_id": 1})

    def test_a_forwarded_file_is_asked_for_with_the_outer_message_and_says_it_is_forwarded(self):
        self.configure()
        inner = {"id": 77, "text": "", "attaches": [document()]}
        self.incoming(msg(1, DM, PEER, "", t=T0 + 1, link={"type": "FORWARD", "chat_id": 999, "message": inner}))
        self.assertEqual(self.max.links, [(DM, 1, 601)], "live on 02.12.2026: the outer ids give the link")
        self.assertEqual(len(self.documents()), 1)
        self.assertIn("пересланное", self.documents()[0]["text"])

    def test_the_caption_stays_within_1024_units(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "я" * 3000, t=T0 + 1), photo()))
        caption = self.photos()[0]["text"]
        self.assertLessEqual(text_mod.utf16_len(caption), 1024)
        self.assertIn("обрезано", caption)

    def test_other_attachments_of_the_message_stay_marks_in_the_caption(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo(), {"type": "SHARE", "url": "x"}))
        self.assertIn("[ссылка]", self.photos()[0]["text"])

    def test_with_media_off_photos_and_files_stay_marks_and_nothing_is_fetched(self):
        self.configure(media=None)
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()),
                      with_attaches(msg(2, DM, PEER, "", t=T0 + 2), document()))
        self.assertEqual(self.photos() + self.documents(), [])
        texts = self.texts_in(self.thread())
        self.assertIn("[фото]", texts[-2])
        self.assertIn("[файл]", texts[-1])
        self.assertEqual(self.served.urls, [])
        self.assertEqual(self.max.links, [])

    def test_several_photos_or_files_in_one_message_stay_marks(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo(1), photo(2), photo(3)),
                      with_attaches(msg(2, DM, PEER, "", t=T0 + 2), photo(4), document()))
        self.assertEqual(self.photos() + self.documents(), [])
        texts = self.texts_in(self.thread())
        self.assertEqual(texts[-2].count("[фото]"), 3)
        self.assertIn("[файл]", texts[-1])
        self.assertEqual(self.served.urls, [])

    def test_a_voice_message_with_a_photo_stays_a_voice_message(self):
        self.configure()
        voice = {"type": "AUDIO", "url": "https://a.oneme.ru/?signatureToken=S", "duration": 3000}
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice, photo()))
        self.assertEqual(self.photos(), [])
        self.assertEqual(len([p for p in self.wire.posts if "voice" in p]), 1)

    def test_a_sender_hidden_while_the_file_is_downloaded_is_not_posted(self):
        self.configure()
        served = self.served

        async def hide_and_serve(url, **kw):
            self.bridge.links.apply(TG_DM, 555, PEER, True)
            return await served(url, **kw)
        self.bridge._fetch = hide_and_serve
        self.incoming(with_attaches(msg(1, DM, PEER, "подпись", t=T0 + 1), photo()))
        self.assertEqual(self.photos(), [])
        self.assertFalse([p for p in self.wire.posts if "подпись" in p["text"]])
        self.assertTrue(self.bridge.links.seen(DM, 1))

    def test_the_download_is_bounded_by_the_configured_limit(self):
        self.configure(media={"max_bytes": 5 * MB})
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()),
                      with_attaches(msg(2, DM, PEER, "", t=T0 + 2), document()))
        self.assertEqual(self.served.limits, [5 * MB, 5 * MB])

    def test_media_works_in_the_group_layout_too(self):
        self.go(self.bridge.configure(settings(media=MEDIA)))
        self.go(self.bridge.idle())
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(len(self.photos()), 1)
        self.assertEqual(self.photos()[0]["thread_id"], TG_THREAD)


class LinkTest(MediaCase):
    def test_after_a_429_the_file_goes_without_asking_max_again(self):
        self.configure()
        self.wire.document_errors = [contract.TelegramError(429, retry_after=30)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document()))
        self.assertIn(30, self.clock.slept)
        self.assertEqual(len(self.max.links), 1, "the file waited in memory: no new link")
        self.assertEqual(len(self.served.urls), 1, "and no second download")
        self.assertEqual([d["document"] for d in self.documents()], [PDF])

    def test_while_telegram_is_down_the_photo_is_downloaded_once(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(None), contract.TelegramError(502),
                                  contract.TelegramError(None)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.served.urls, [PHOTO_URL])
        self.assertEqual([p["photo"] for p in self.photos()], [WEBP])


    def test_the_link_is_asked_for_right_before_the_upload_not_when_queued(self):
        self.configure()
        self.max.chats[NEW_DM] = new_dialog()  # a new chat: its topic, intro and card come first
        self.incoming(with_attaches(msg(1, NEW_DM, OTHER_PERSON, "", t=T0 + 1), document()))
        self.assertEqual(self.max.links, [(NEW_DM, 1, 601)])
        self.assertEqual(self.wire.posts[-1].get("document"), PDF)
        self.assertEqual(self.max.posts_before_link, [len(self.wire.posts) - 1],
                         "the intro of the new topic went before the link was asked for")

    def test_a_file_link_that_answers_404_is_asked_for_once_more(self):
        self.configure()
        self.served.next = [media_mod.MediaError(404)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document()))
        self.assertEqual(len(self.max.links), 2)
        self.assertEqual(len(self.documents()), 1)

    def test_an_expired_photo_is_read_again_from_max(self):
        self.configure()
        self.served.failing[PHOTO_URL] = media_mod.MediaError(403)
        self.max.again[(DM, 1)] = with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo(url=NEW_PHOTO_URL))
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.served.urls, [PHOTO_URL, NEW_PHOTO_URL])
        self.assertEqual([p["photo"] for p in self.photos()], [WEBP_FRESH])

    def test_the_photo_read_again_is_the_same_photo_not_another_one_of_the_message(self):
        self.configure()
        self.served.failing[PHOTO_URL] = media_mod.MediaError(403)
        other = "https://i.oneme.ru/i?r=SECRET-OTHER-PHOTO&expires=1796320000"
        self.max.again[(DM, 1)] = with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo(pid=999, url=other),
                                                photo(url=NEW_PHOTO_URL))
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.served.urls, [PHOTO_URL, NEW_PHOTO_URL])

    def test_still_failing_after_asking_again_goes_as_text_and_the_bridge_goes_on(self):
        self.configure()
        self.served.failing[PHOTO_URL] = media_mod.MediaError(403)
        self.incoming(with_attaches(msg(1, DM, PEER, "смотри", t=T0 + 1), photo()),
                      msg(2, DM, PEER, "следующее", t=T0 + 2))
        texts = self.texts_in(self.thread())
        self.assertIn("фото", texts[-2])
        self.assertIn("MAX", texts[-2])
        self.assertIn("смотри", texts[-2])
        self.assertIn("следующее", texts[-1])
        self.assertEqual(self.photos(), [])
        self.assertLessEqual(len(self.served.urls), 2, "asked again once, not in a loop")
        self.assertEqual(self.bridge.links.lookup(TG_DM, self.wire.posts[-2]["message_id"]),
                         {"max_chat_id": DM, "max_message_id": 1})

    def test_a_file_that_waited_never_goes_with_the_next_post_of_someone_else(self):
        """The sender of a waiting file is hidden during the pause: the next post (another person's photo)
        carries its own photo, never the bytes that waited."""
        self.configure()
        self.max.chats[NEW_DM] = new_dialog()
        self.wire.document_errors = [contract.TelegramError(429, retry_after=11)]

        async def hide_and_another_comes():
            self.bridge.links.apply(TG_DM, 5555, PEER, True)
            await self.bridge.on_message(with_attaches(msg(1, NEW_DM, OTHER_PERSON, "", t=T0 + 2), photo()))
        self.clock.hooks[11] = hide_and_another_comes
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document()))
        self.go(self.bridge.idle())
        self.assertEqual(self.documents(), [], "the hidden sender's file is not posted")
        self.assertEqual([p["photo"] for p in self.photos()], [WEBP])
        self.assertEqual(self.photos()[0]["thread_id"], self.thread(NEW_DM))

    def test_a_file_waits_while_max_is_disconnected_and_goes_when_it_is_back(self):
        self.configure()
        self.restart()
        self.max.add(msg(1, DM, PEER, "сначала текст", t=T0 + 1))
        self.max.add(with_attaches(msg(2, DM, PEER, "", t=T0 + 2), document()))
        self.wire.errors = [contract.TelegramError(None)]  # the text waits a second: MAX drops meanwhile

        async def max_drops():
            self.connection.state = "connecting"
        self.clock.hooks[1] = max_drops

        async def max_is_back():
            self.connection.state = "ready"
            await self.bridge.on_ready()
        self.clock.hooks[30] = max_is_back
        self.configure()
        self.assertEqual([d["document"] for d in self.documents()], [PDF], "the file itself, not a text")
        self.assertEqual(self.max.links, [(DM, 2, 601)])
        self.assertFalse([t for t in self.texts_in(self.thread()) if NAME in t])

    def test_a_file_whose_max_stays_away_goes_as_text_after_ten_minutes_and_the_bridge_goes_on(self):
        self.configure()
        self.restart()
        self.max.add(msg(1, DM, PEER, "сначала текст", t=T0 + 1))
        self.max.add(with_attaches(msg(2, DM, PEER, "", t=T0 + 2), document()))
        self.max.add(msg(3, DM, PEER, "после файла", t=T0 + 3))
        self.wire.errors = [contract.TelegramError(None)]

        async def max_drops():
            self.connection.state = "connecting"
        self.clock.hooks[1] = max_drops
        start = self.clock()
        self.configure()
        texts = self.texts_in(self.thread())
        self.assertIn(NAME, texts[-2])
        self.assertIn("MAX", texts[-2])
        self.assertIn("после файла", texts[-1])
        self.assertEqual(self.documents(), [])
        self.assertGreaterEqual(self.clock() - start, 600, "it waited ten minutes for MAX")
        self.assertLess(self.clock() - start, 700)

    def test_a_file_link_max_does_not_give_goes_as_text(self):
        for error in (RuntimeError("Missing payload"), asyncio.TimeoutError()):
            with self.subTest(error=error):
                self.max.link_error = error
                self.configure()
                mid = 10 + len(self.max.links)
                self.incoming(with_attaches(msg(mid, DM, PEER, "", t=T0 + mid), document()))
                text = self.texts_in(self.thread())[-1]
                self.assertIn(NAME, text)
                self.assertIn("MAX", text)
                self.assertEqual(self.documents(), [])


class RefusalTest(MediaCase):
    def test_a_file_max_marks_unsafe_is_never_downloaded(self):
        self.configure()
        self.max.unsafe = True
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document(name="счёт.exe", size=2400)),
                      msg(2, DM, PEER, "следующее", t=T0 + 2))
        self.assertEqual(self.served.urls, [])
        self.assertEqual(self.documents(), [])
        texts = self.texts_in(self.thread())
        self.assertIn("опасн", texts[-2])
        self.assertIn("счёт.exe", texts[-2])
        self.assertIn("2 КБ", texts[-2])
        self.assertIn("MAX", texts[-2])
        self.assertIn("следующее", texts[-1])

    def test_a_file_link_without_a_clear_safe_flag_counts_as_unsafe(self):
        self.configure()
        self.max.unsafe = None  # MAX said nothing either way: not downloaded
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document()))
        self.assertEqual(self.served.urls, [])
        self.assertIn("опасн", self.texts_in(self.thread())[-1])

    def test_a_file_over_the_limit_is_not_downloaded_and_goes_as_text(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document(size=73 * MB)))
        self.assertEqual(self.served.urls, [])
        self.assertEqual(self.max.links, [], "the size is known: no link either")
        text = self.texts_in(self.thread())[-1]
        self.assertIn(NAME, text)
        self.assertIn("73 МБ", text)
        self.assertIn("MAX", text)

    def test_a_photo_over_the_limit_is_cut_off_and_goes_as_text(self):
        self.configure(media={"max_bytes": 32})
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.served.limits, [32], "reading stops at the limit")
        self.assertEqual(self.photos() + self.documents(), [])
        text = self.texts_in(self.thread())[-1]
        self.assertIn("фото", text)
        self.assertIn("больше", text, "it says why: too big, not a failure")
        self.assertIn("MAX", text)

    def test_a_photo_over_10_mb_goes_as_a_document(self):
        self.configure()
        big = b"RIFF\x10\x00\x00\x00WEBPVP8X" + b"\x00" * (10 * MB)
        self.served.content[PHOTO_URL] = big
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.photos(), [], "Telegram takes photos up to 10 MB")
        self.assertEqual(len(self.documents()), 1)
        self.assertEqual(len(self.documents()[0]["document"]), len(big))

    def test_a_photo_telegram_does_not_take_as_a_photo_goes_as_a_document(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(400)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.photos(), [])
        self.assertEqual([d["document"] for d in self.documents()], [WEBP])
        self.assertEqual(self.linked(self.documents()[0]), {"max_chat_id": DM, "max_message_id": 1})

    def test_an_attachment_telegram_does_not_take_at_all_goes_as_text_and_the_next_goes_on(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(400)]
        self.wire.document_errors = [contract.TelegramError(413), contract.TelegramError(400)]
        self.incoming(with_attaches(msg(1, DM, PEER, "раз", t=T0 + 1), photo()),
                      with_attaches(msg(2, DM, PEER, "два", t=T0 + 2), document()),
                      msg(3, DM, PEER, "следующее", t=T0 + 3))
        texts = self.texts_in(self.thread())
        self.assertEqual(texts[-1].split("\n")[-1], "следующее")
        self.assertIn("раз", texts[-3])
        self.assertIn("[фото", texts[-3])
        self.assertIn("два", texts[-2])
        self.assertIn(NAME, texts[-2])
        self.assertEqual(self.photos() + self.documents(), [])
        self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_a_topic_deleted_under_a_photo_is_made_again_and_the_photo_goes_there(self):
        self.configure()
        old = self.thread()
        self.wire.dead[old] = 99
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertNotEqual(self.thread(), old)
        self.assertEqual([p["thread_id"] for p in self.photos()], [self.thread()])

    def test_telegram_not_reached_or_5xx_makes_the_queue_wait_and_the_photo_itself_goes_later(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(None), contract.TelegramError(502)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(len(self.photos()), 1)
        self.assertEqual([t for t in self.texts_in(self.thread()) if "фото" in t], [], "no text version")
        self.assertTrue(self.clock.slept, "it waited before trying again")
        self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_a_bad_token_stops_posting_as_for_text(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(401)]
        self.wire.document_errors = [contract.TelegramError(401)]
        self.wire.errors = [contract.TelegramError(401)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.wire.photo_errors, [], "the photo was tried")
        self.assertEqual(self.bridge.state()["telegram"], "refused")
        self.assertFalse(self.bridge.links.seen(DM, 1), "not handled: it goes once a new token comes")


class UnknownOutcomeTest(MediaCase):
    def test_an_upload_that_timed_out_is_not_posted_a_second_time(self):
        self.configure()
        for i, error in enumerate((contract.TelegramError(None, timed_out=True), asyncio.TimeoutError())):
            with self.subTest(error=error):
                self.wire.posts.clear()
                mid = 10 * (i + 1)
                self.wire.photo_errors = [error]
                self.incoming(with_attaches(msg(mid, DM, PEER, "", t=T0 + mid), photo()),
                              msg(mid + 1, DM, PEER, "следующее", t=T0 + mid + 1))
                self.assertEqual(self.photos() + self.documents(), [])
                texts = self.texts_in(self.thread())
                self.assertEqual(len(texts), 1, texts)
                self.assertIn("следующее", texts[0])
                self.assertTrue(self.bridge.links.seen(DM, mid), "handled: never posted again")

    def test_it_is_not_posted_again_after_a_restart(self):
        self.configure()
        self.wire.photo_errors = [contract.TelegramError(None, timed_out=True)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.restart()
        self.configure()
        self.assertEqual(self.photos(), [])
        self.assertEqual([t for t in self.texts_in(self.thread()) if "фото" in t], [])


class CatchUpTest(MediaCase):
    def test_a_photo_that_came_during_a_restart_lands_as_a_photo(self):
        self.configure()
        self.restart()
        self.max.add(with_attaches(msg(1, DM, PEER, "пока вас не было", t=T0 + 1), photo()))
        self.configure()
        self.assertEqual(len(self.photos()), 1)
        self.assertIn("пока вас не было", self.photos()[0]["text"])


class FileNameTest(MediaCase):
    def test_a_file_name_cannot_hide_its_extension_or_carry_a_path(self):
        names = ["счёт\u202efdp.exe", "../../etc/passwd", "a\\b\nc\x00.p\u2028d\u2029f", "\u200b", ""]
        self.configure()
        for i, raw in enumerate(names):
            self.incoming(with_attaches(msg(i + 1, DM, PEER, "", t=T0 + i + 1), document(fid=600 + i, name=raw)))
        got = [d["filename"] for d in self.documents()]
        self.assertEqual(len(got), len(names))
        self.assertEqual(got[0], "счётfdp.exe", "the real extension, in the order the bytes have it")
        for name in got:
            self.assertFalse(set(name) & {"/", "\\"}, name)
            self.assertFalse([c for c in name if unicodedata.category(c)[0] == "C"], name)
        self.assertTrue(got[1].endswith("etcpasswd"))
        self.assertEqual(got[2], "abc.pdf", "control characters and line or paragraph separators go")
        self.assertEqual(got[3:], ["file", "file"], "a name with nothing left still has one")

    def test_a_long_name_keeps_its_extension(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document(name="р" * 300 + ".pdf")))
        filename = self.documents()[0]["filename"]
        self.assertTrue(filename.endswith(".pdf"))
        self.assertLessEqual(len(filename), 128)

    def test_the_name_in_a_text_post_is_made_visible(self):
        self.configure()
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), document(name="счёт‮fdp.exe", size=90 * MB)))
        text = self.texts_in(self.thread())[-1]
        self.assertNotIn("‮", text)
        self.assertIn("\\u202e", text)


class LogTest(MediaCase):
    def test_the_log_has_no_url_token_file_name_or_text(self):
        with self.assertLogs("max_messenger.sidecar", level="DEBUG") as logs:
            logging.getLogger("max_messenger.sidecar").info("start")
            self.configure()
            self.served.failing[PHOTO_URL] = media_mod.MediaError(403)
            self.wire.document_errors = [contract.TelegramError(400), contract.TelegramError(None, timed_out=True)]
            self.incoming(with_attaches(msg(1, DM, PEER, "секретный текст", t=T0 + 1), photo()),
                          with_attaches(msg(2, DM, PEER, "", t=T0 + 2), document()),
                          with_attaches(msg(3, DM, PEER, "", t=T0 + 3), document(fid=602)))
            self.max.unsafe = True
            self.incoming(with_attaches(msg(4, DM, PEER, "", t=T0 + 4), document(fid=603)))
        text = "\n".join(logs.output)
        for secret in ("SECRET", "oneme", NAME, "Резюме", "секретный", TOKEN, "Олег"):
            self.assertNotIn(secret, text)


class SettingsTest(MediaCase):
    def test_media_settings_are_checked_on_the_way_in(self):
        for bad in ("yes", True, {"max_bytes": 0}, {"max_bytes": 51 * MB}, {"max_bytes": "20"}, {}):
            with self.subTest(media=bad):
                answer = self.go(self.bridge.configure_dm(dm_settings(media=bad)))
                self.assertEqual(answer["status"], "invalid_arguments")
        self.assertEqual(self.configure(media=None)["status"], "ok")
        self.assertEqual(self.configure(media={"max_bytes": 50 * MB})["status"], "ok")

    def test_media_turned_off_while_a_photo_waits_posts_its_mark_and_the_bridge_goes_on(self):
        self.configure()

        async def turn_off():
            await self.bridge.configure_dm(dm_settings(media=None))
        self.clock.hooks[7] = turn_off
        self.wire.photo_errors = [contract.TelegramError(429, retry_after=7)]
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()),
                      msg(2, DM, PEER, "следующее", t=T0 + 2))
        self.assertEqual(self.photos(), [])
        texts = self.texts_in(self.thread())
        self.assertIn("[фото]", texts[-2])
        self.assertIn("следующее", texts[-1])
        self.assertEqual(self.served.urls, [PHOTO_URL], "nothing fetched once it is off")

    def test_a_plugin_that_does_not_know_media_leaves_it_off(self):
        self.go(self.bridge.configure_dm(dm_settings()))
        self.go(self.bridge.idle())
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), photo()))
        self.assertEqual(self.photos(), [])
        self.assertEqual(self.served.urls, [])


OTHER_PERSON, NEW_DM = 5005, 18


def new_dialog():
    return {"id": NEW_DM, "type": "DIALOG", "title": None, "participants": {1001: 0, OTHER_PERSON: 0},
            "participants_count": 2, "last_event_time": int((T0 + 1) * 1000), "link": None}


if __name__ == "__main__":
    unittest.main()
