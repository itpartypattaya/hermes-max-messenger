"""Requirements for a voice message from a topic to MAX (0.8.0, owner's decision 03.12.2026: re-encode first).

What a person relies on ("I recorded a voice reply in the topic: the person in MAX must get it"):
- MAX refused Telegram's voice notes as they are and took them re-encoded to Ogg Opus, mono, 48 kHz, 32 kbit/s
  (PyMax #103, a live report on 2.4.1); so a voice from a topic goes to MAX in exactly that form, its length
  taken from what is sent;
- without ffmpeg, or when ffmpeg fails, the voice goes as it came, as before (nothing gets worse), and the log
  says why; ffmpeg never hangs the reply;
- photos, documents, videos and audio files never go through it;
- nothing of the voice lands on disk on the way.
"""
import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from _helpers import sidecar_module
from _fake_max import FakeConnection
from test_sidecar_dm import SAY_ID, DmCase, DmTelegram, bridge_mod, journal_mod, links_mod, ogg

voice_out = sidecar_module("voice_out")
media = sidecar_module("media")

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


class FakeRun:
    """Stands in for ffmpeg: records the arguments and the bytes it got, answers with its own bytes."""

    def __init__(self, out=None, code=0, delay=0.0):
        self.out, self.code, self.delay = out if out is not None else ogg(9), code, delay
        self.calls = []

    async def __call__(self, args, data, timeout):
        self.calls.append((list(args), bytes(data), timeout))
        await asyncio.sleep(self.delay)
        return self.code, self.out


class ConvertTest(unittest.TestCase):
    def test_the_voice_is_re_encoded_exactly_as_max_took_it(self):
        run = FakeRun()
        out = asyncio.run(voice_out.convert(ogg(7), run=run, which=lambda name: "/usr/bin/ffmpeg"))
        self.assertEqual(out, ogg(9))
        (args, data, timeout), = run.calls
        self.assertEqual(args[0], "/usr/bin/ffmpeg")
        joined = " ".join(args)
        for part in ("-c:a libopus", "-b:a 32k", "-ar 48000", "-ac 1", "-f ogg", "pipe:0", "pipe:1"):
            self.assertIn(part, joined)
        self.assertEqual(data, ogg(7), "the voice goes through stdin: nothing on disk")
        self.assertLessEqual(timeout, 60)

    def test_without_ffmpeg_or_when_it_fails_nothing_is_converted_and_nothing_raises(self):
        self.assertIsNone(asyncio.run(voice_out.convert(ogg(7), run=FakeRun(), which=lambda name: None)))
        for run in (FakeRun(code=1), FakeRun(out=b""), FakeRun(out=b"not ogg at all")):
            with self.subTest(code=run.code, out=run.out[:8]):
                self.assertIsNone(asyncio.run(voice_out.convert(ogg(7), run=run, which=lambda name: "ffmpeg")))

    def test_a_hanging_ffmpeg_is_cut_off(self):
        out = asyncio.run(asyncio.wait_for(voice_out.convert(ogg(7), run=FakeRun(delay=30), which=lambda n: "ffmpeg",
                                                             timeout=0.05), timeout=10))
        self.assertIsNone(out)


class BridgeVoiceTest(DmCase):
    def make_bridge(self, notices=()):
        self.converted = []
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            journal=journal_mod.Journal(self.dir / "journal.jsonl"), notices=list(notices),
            telegram_factory=lambda token: DmTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch, voice_out=self.voice_out)

    async def voice_out(self, data):
        self.converted.append(bytes(data))
        return self.answer

    def setUp(self):
        self.answer = ogg(9)
        super().setUp()
        self.configure()

    def test_a_voice_from_a_topic_goes_to_max_re_encoded_with_its_length(self):
        self.wire.files["vo"] = (ogg(7), "voice/file_2.oga")
        self.say("", file={"kind": "voice", "file_id": "vo", "size": 52})
        self.assertEqual(self.converted, [ogg(7)])
        attachment = self.max.attachments[0]
        self.assertEqual((attachment["kind"], attachment["data"], attachment["duration"]), ("voice", ogg(9), 9))
        self.assertTrue(attachment["name"].endswith(".ogg"))
        self.assertEqual(self.journal()[-1]["state"], "sent_verified")

    def test_without_a_conversion_the_voice_goes_as_it_came(self):
        self.answer = None
        self.wire.files["vo"] = (ogg(7), "voice/file_2.oga")
        self.say("", file={"kind": "voice", "file_id": "vo", "size": 52})
        attachment = self.max.attachments[0]
        self.assertEqual((attachment["data"], attachment["duration"]), (ogg(7), 7))
        self.assertEqual(self.journal()[-1]["state"], "sent_verified")

    def test_other_files_never_go_through_the_converter(self):
        self.wire.files.update({"ph": (b"\xff\xd8jpeg", "photos/file_1.jpg"), "au": (b"ID3mp3", "music/file_4.mp3"),
                                "doc": (b"%PDF", "documents/file_3.pdf")})
        for n, (kind, fid) in enumerate((("photo", "ph"), ("audio", "au"), ("document", "doc"))):
            self.say("", message_id=SAY_ID + n, file={"kind": kind, "file_id": fid, "size": 6})
        self.assertEqual(self.converted, [])
        self.assertEqual(len(self.max.sent), 3)


@unittest.skipUnless(FFMPEG, "a real ffmpeg with libopus; the server has one")
class RealFfmpegTest(unittest.TestCase):
    def test_a_stereo_voice_of_another_rate_becomes_mono_opus_in_ogg_of_the_same_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.ogg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=16000",
                            "-ac", "2", "-c:a", "libopus", "-b:a", "64k", str(source)], check=True, timeout=60)
            out = asyncio.run(voice_out.convert(source.read_bytes()))
            self.assertIsNotNone(out)
            result = Path(tmp) / "out.ogg"
            result.write_bytes(out)
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels,sample_rate",
                                    "-show_entries", "format=format_name", "-of", "default=nw=1", str(result)],
                                   capture_output=True, text=True, check=True, timeout=60).stdout
            for line in ("codec_name=opus", "channels=1", "sample_rate=48000", "format_name=ogg"):
                self.assertIn(line, probe)
            self.assertEqual(media.ogg_seconds(out), 3)


if __name__ == "__main__":
    unittest.main()
