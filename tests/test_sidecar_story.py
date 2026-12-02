"""Requirements for a story of the account (0.9.0), sidecar side.

What a person relies on ("put this vacancy in my stories for two days, with the button to it"):
- a picture of any size becomes a 1080×1920 story picture: the whole picture fits, nothing of it is cut, and the
  band at the bottom where MAX draws the link button stays free of it;
- the draft is that very picture, frozen: what the person saw before saying yes is what is published; a picture
  changed after the preview is not published at all;
- the link is https with a real host, without a login in it; a punycode host is shown decoded, so a look-alike
  domain cannot hide; anything else is refused before any work;
- one yes is one story; it counts as checked only when reading it back shows the same link (or none, when none
  was given); a publish that may have reached MAX is `unknown` and never repeated;
- not a picture, too big, missing, or no ffmpeg on the machine: a clear answer, nothing published;
- the journal holds states and ids, never the link or a path.
"""
import asyncio
import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

from _fake_max import FakeConnection, FakeMax
from _helpers import POSIX, sidecar_module

send = sidecar_module("send")
story = sidecar_module("story")
journal_mod = sidecar_module("journal")
contract = sidecar_module("contract")

LINK = "https://hh.ru/vacancy/123456"
FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def png(width=600, height=400, rgb=(230, 20, 20)) -> bytes:
    """A real PNG of one colour, built with the standard library."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    row = b"\x00" + bytes(rgb) * width
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


class StoryMax(FakeMax):
    """MAX that publishes stories: `send_story` as PyMax 2.5.0 `Story.model_dump()`, `story` reads one back."""

    def __init__(self):
        super().__init__()
        self.stories = {}
        self.published = []        # (sha256 of the bytes, link) as handed to PyMax
        self.story_error = None
        self.stored_link = "same"   # what MAX keeps as the link: "same", another URL, or None (no layer)

    async def send_story(self, data, link=None):
        self.calls.append("send_story")
        self.published.append((hashlib.sha256(bytes(data)).hexdigest(), link))
        await self._wait()
        if self.story_error is not None:
            raise self.story_error
        kept = link if self.stored_link == "same" else self.stored_link
        layers = [] if kept is None else [{"type": 0, "coordinates": {"x": 0.5, "y": 0.9, "w": 0.78, "h": 0.055},
                                           "clickable_link": {"url": kept, "check_result": None}}]
        found = {"id": 9000 + len(self.published), "cid": 1, "media": {}, "layers": layers, "settings": 1,
                 "expiration": 172_800_000}
        self.stories[found["id"]] = found
        return dict(found)

    async def story(self, story_id):
        self.calls.append("story")
        await self._wait()
        return self.stories.get(story_id)


class FakeFfmpeg:
    """Stands in for ffmpeg: writes a JPEG to the output path (the last argument)."""

    def __init__(self):
        self.runs = []
        self.fail = False

    async def __call__(self, args, timeout):
        self.runs.append(list(args))
        if self.fail:
            return 1
        Path(args[-1]).write_bytes(b"\xff\xd8\xff\xe0" + b"story" * 200)
        return 0


class StoryBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.picture = self.dir / "vacancy.png"
        self.picture.write_bytes(png())
        self.max = StoryMax()
        self.ffmpeg = FakeFfmpeg()
        self.which = lambda name: f"/usr/bin/{name}"
        self.sender = self.new_sender()

    def tearDown(self):
        for p in (self.dir / "stories").glob("*") if (self.dir / "stories").exists() else ():
            os.chmod(p, 0o600)
        self.tmp.cleanup()

    def new_sender(self):
        stories = story.Stories(self.dir / "stories", run=self.ffmpeg, which=lambda name: self.which(name))
        return send.Sender(FakeConnection(self.max), journal_mod.Journal(self.dir / "journal.jsonl"), stories=stories)

    def prepare(self, image=None, link=LINK, session="s1"):
        args = {"session_key": session, "image_path": str(image or self.picture)}
        if link is not None:
            args["link"] = link
        return asyncio.run(self.sender.prepare_story(args))

    def send(self, draft_id, session="s1"):
        return asyncio.run(self.sender.send({"session_key": session, "draft_id": draft_id}))


class PrepareStoryTest(StoryBase):
    def test_a_picture_becomes_a_frozen_story_draft_and_nothing_is_published(self):
        answer = self.prepare()
        self.assertEqual((answer["status"], answer["kind"]), ("draft_ready", "story"))
        image = Path(answer["image"])
        self.assertEqual(image.parent, self.dir / "stories")
        self.assertTrue(image.read_bytes().startswith(b"\xff\xd8\xff"), "a JPEG made by ffmpeg")
        self.assertEqual(answer["link"], {"url": LINK, "host": "hh.ru", "host_shown": "hh.ru", "punycode": False})
        self.assertEqual(self.max.published, [])
        self.assertEqual(len(self.ffmpeg.runs), 1)
        self.assertNotIn(str(self.picture), self.ffmpeg.runs[0], "ffmpeg reads our own copy, not the agent's path")
        if POSIX:
            self.assertEqual(image.stat().st_mode & 0o777, 0o400)

    def test_a_story_without_a_link_is_a_story_without_a_button(self):
        answer = self.prepare(link=None)
        self.assertEqual((answer["status"], answer["link"]), ("draft_ready", None))
        self.assertEqual(self.send(answer["draft_id"])["status"], "sent_verified")
        self.assertEqual(self.max.published[0][1], None)

    def test_a_link_that_is_not_plain_https_is_refused_before_anything(self):
        for bad in ("http://hh.ru/v", "https://", "https:///v", "javascript:alert(1)", "hh.ru/v",
                    "https://user:pw@hh.ru/v", "https://hh.ru/a b", "https://hh.ru/\nx", "https://" + "a" * 2100,
                    "", 5):
            with self.subTest(link=bad):
                self.assertEqual(self.prepare(link=bad)["status"], "invalid_link" if isinstance(bad, str)
                                 else "invalid_arguments")
        self.assertEqual((self.ffmpeg.runs, self.max.calls), ([], []))

    def test_a_punycode_host_is_shown_decoded(self):
        answer = self.prepare(link="https://xn--d1acpjx3f.xn--p1ai/vacancy")
        self.assertEqual(answer["link"]["host"], "xn--d1acpjx3f.xn--p1ai")
        self.assertEqual(answer["link"]["host_shown"], "яндекс.рф")
        self.assertIs(answer["link"]["punycode"], True)

    def test_a_look_alike_host_in_unicode_is_flagged_too_and_hidden_characters_are_refused(self):
        # review: "https://аpple.com" (a Cyrillic "а") must be flagged like its xn-- form
        answer = self.prepare(link="https://\u0430pple.com/x")
        self.assertIs(answer["link"]["punycode"], True)
        self.assertEqual(answer["link"]["host"], "xn--pple-43d.com")
        self.assertEqual(answer["link"]["host_shown"], "\u0430pple.com")
        for bad in ("https://%65vil.example/x", "https://evil.com\\hh.ru/", "https://hh.ru\u200b.evil.com/", "https://hh.ru/a\u200bb",
                    "https://hh.ru/\u202ex"):
            with self.subTest(link=bad):
                self.assertEqual(self.prepare(link=bad)["status"], "invalid_link")

    def test_a_publish_of_unknown_outcome_warns_the_next_story(self):
        # review: a story that may be live must not be published again unseen
        self.max.story_error = asyncio.TimeoutError()
        self.send(self.prepare()["draft_id"])
        self.max.story_error = None
        self.assertEqual(self.prepare()["warning"], "recent_uncertain_send")

    def test_not_a_picture_too_big_or_missing_is_a_clear_answer(self):
        text = self.dir / "notes.txt"
        text.write_text("TELEGRAM_BOT_TOKEN=123", encoding="utf-8")
        big = self.dir / "big.png"
        big.write_bytes(png()[:16] + b"\x00" * (story.LIMIT + 1))
        for path, status in ((text, "not_an_image"), (big, "too_big"), (self.dir / "nope.png", "file_not_found"),
                             (self.dir, "file_not_found")):
            with self.subTest(status=status):
                self.assertEqual(self.prepare(image=path)["status"], status)
        self.assertEqual((self.ffmpeg.runs, self.max.published), ([], []))

    def test_without_ffmpeg_no_story_can_be_prepared(self):
        self.which = lambda name: None
        self.assertEqual(self.prepare()["status"], "ffmpeg_missing")
        self.ffmpeg.fail, self.which = True, lambda name: f"/usr/bin/{name}"
        self.assertEqual(self.prepare()["status"], "not_an_image")

    def test_wrong_arguments_never_reach_ffmpeg_or_max(self):
        for args in ({"session_key": "s1"}, {"session_key": "s1", "image_path": 5},
                     {"session_key": "", "image_path": str(self.picture)}):
            self.assertEqual(asyncio.run(self.sender.prepare_story(args))["status"], "invalid_arguments")
        self.assertEqual((self.ffmpeg.runs, self.max.calls), ([], []))


class PublishStoryTest(StoryBase):
    def test_one_yes_is_one_story_with_the_link_checked_by_reading_back(self):
        answer = self.prepare()
        frozen = hashlib.sha256(Path(answer["image"]).read_bytes()).hexdigest()
        result = self.send(answer["draft_id"])
        self.assertEqual(result["status"], "sent_verified")
        self.assertEqual(self.max.published, [(frozen, LINK)])
        self.assertEqual(self.send(answer["draft_id"])["status"], "sent_verified", "a second call reads the outcome")
        self.assertEqual(len(self.max.published), 1)

    def test_a_story_read_back_with_another_link_or_none_is_unverified(self):
        for stored in ("https://evil.example/x", None):
            with self.subTest(stored=stored):
                self.max.stored_link = stored
                self.assertEqual(self.send(self.prepare()["draft_id"])["status"], "sent_unverified")

    def test_a_picture_changed_after_the_preview_is_not_published(self):
        answer = self.prepare()
        self.assertEqual(answer["digest"], hashlib.sha256(Path(answer["image"]).read_bytes()).hexdigest())
        image = Path(answer["image"])
        os.chmod(image, 0o600)
        image.write_bytes(b"\xff\xd8\xff\xe0 another picture")
        result = self.send(answer["draft_id"])
        self.assertEqual((result["status"], result.get("reason")), ("failed_before_send", "file_changed"))
        self.assertNotIn("refused", result["hint"], "review: not told as a refusal of MAX")
        self.assertEqual(self.max.published, [])

    def test_a_layer_without_a_link_does_not_spoil_the_check(self):
        real = self.max.send_story

        async def with_a_sticker_layer(data, link=None):
            found = await real(data, link)
            found["layers"].append({"type": 1, "coordinates": {}})
            self.max.stories[found["id"]] = found
            return found

        self.max.send_story = with_a_sticker_layer
        self.assertEqual(self.send(self.prepare()["draft_id"])["status"], "sent_verified")

    def test_old_story_pictures_go_at_sidecar_start(self):
        folder = self.dir / "stories"
        folder.mkdir()
        old = folder / "old.jpg"
        old.write_bytes(b"\xff\xd8\xff")
        os.utime(old, (1, 1))
        os.chmod(old, 0o400)
        story.Stories(folder).clean()
        self.assertFalse(old.exists())

    def test_a_publish_that_may_have_reached_max_is_unknown_and_never_repeated(self):
        self.max.story_error = asyncio.TimeoutError()
        draft_id = self.prepare()["draft_id"]
        self.assertEqual(self.send(draft_id)["status"], "unknown")
        self.max.story_error = None
        self.assertEqual(self.send(draft_id)["status"], "unknown")
        self.assertEqual(len(self.max.published), 1)

    def test_an_explicit_refusal_of_max_is_failed_before_send(self):
        for error in (contract.NotSent(), contract.NotUploaded()):
            with self.subTest(error=type(error).__name__):
                self.max.story_error = error
                self.assertEqual(self.send(self.prepare()["draft_id"])["status"], "failed_before_send")

    def test_another_session_cannot_publish_and_a_new_draft_replaces_the_story(self):
        draft_id = self.prepare()["draft_id"]
        self.assertEqual(self.send(draft_id, session="s2")["status"], "draft_unknown")
        asyncio.run(self.sender.prepare({"session_key": "s1", "chat_id": 11, "text": "x"}))
        self.assertEqual(self.send(draft_id)["status"], "superseded")
        self.assertEqual(self.max.published, [])

    def test_the_journal_holds_no_link_or_path(self):
        draft_id = self.prepare()["draft_id"]
        self.send(draft_id)
        raw = (self.dir / "journal.jsonl").read_text(encoding="utf-8")
        states = [line for line in raw.splitlines() if draft_id in line]
        self.assertTrue(any('"started"' in s for s in states) and any('"sent_verified"' in s for s in states),
                        "the publish itself is in the journal")
        for secret in ("hh.ru", "vacancy", "stories", ".jpg", ".png"):
            self.assertNotIn(secret, raw)


@unittest.skipUnless(FFMPEG, "a real ffmpeg; the server has one")
class RealFfmpegTest(unittest.TestCase):
    """The real conversion: a wide red picture in a 1080×1920 frame, the link band at the bottom free of it."""

    def pixels(self, path, crop):
        out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"crop={crop}", "-f", "rawvideo",
                              "-pix_fmt", "rgb24", "-"], capture_output=True, check=True, timeout=60).stdout
        reds = out[0::3]
        return sum(reds) / len(reds)

    def test_any_picture_fits_whole_into_1080x1920_and_leaves_the_link_band_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            picture = Path(tmp) / "tall.png"
            picture.write_bytes(png(600, 1200))  # a tall one: fitted to the full height, it would reach the band
            stories = story.Stories(Path(tmp) / "stories")
            frozen, digest = asyncio.run(stories.prepare(str(picture)))
            probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=width,height", "-of", "csv=p=0", str(frozen)],
                                   capture_output=True, text=True, check=True, timeout=60).stdout.strip()
            self.assertEqual(probe, "1080,1920")
            self.assertEqual(hashlib.sha256(Path(frozen).read_bytes()).hexdigest(), digest)
            centre = self.pixels(frozen, "100:100:490:700")
            band = self.pixels(frozen, "1080:100:0:1680")  # PyMax puts the link at y 0.9 ± 0.0275 of 1920
            self.assertGreater(centre, 200, "the picture itself, unchanged")
            self.assertLess(band, centre - 60, "the link band shows the darkened background, not the picture")
            os.chmod(frozen, 0o600)


if __name__ == "__main__":
    unittest.main()
