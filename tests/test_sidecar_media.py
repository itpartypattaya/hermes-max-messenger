"""Requirements for downloading a MAX voice file (`sidecar/media.py`) and the Telegram voice call.

What a person relies on:
- only an https file is fetched; nothing else is even asked for;
- a file over the limit is cut off while reading, also when the server does not say its size, so a
  huge or endless answer cannot eat the sidecar's memory;
- a redirect or any answer but 200 is a failure, not a file;
- a failure never carries the URL (it holds the signature): only a short code;
- the voice post is plain (no `parse_mode`), into the topic, with its length in seconds.

The HTTP session is a fake shaped like aiohttp's (`get` → response with `status`, `headers`,
`content.iter_chunked`): aiohttp is not installed outside the sidecar venv.
"""
import asyncio
import sys
import tracemalloc
import unittest

from _helpers import sidecar_module

media = sidecar_module("media")
telegram_mod = sidecar_module("telegram")

URL = "https://a.oneme.ru/?expires=2&signatureToken=SECRET-SIGNATURE"
MB = 1024 * 1024


class Content:
    def __init__(self, chunks):
        self.chunks = chunks
        self.read = 0

    async def iter_chunked(self, size):
        for c in self.chunks:
            self.read += 1
            await asyncio.sleep(0)
            yield c


class FreshContent:
    """Chunks made while reading, as from a network: each one a new object."""

    def __init__(self, size, count):
        self.size, self.count, self.read = size, count, 0

    async def iter_chunked(self, size):
        for _ in range(self.count):
            self.read += 1
            await asyncio.sleep(0)
            yield b"x" * self.size


class Response:
    def __init__(self, status=200, chunks=(b"OggS",), length=None):
        self.status = status
        self.headers = {} if length is None else {"Content-Length": str(length)}
        self.content = Content(list(chunks))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Session:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.asked = response or Response(), error, []

    def get(self, url, **kwargs):
        self.asked.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def fetch(url=URL, session=None, limit=10 * MB):
    session = session or Session()
    return asyncio.run(media.fetch(url, limit=limit, session_factory=lambda: session)), session


class FetchTest(unittest.TestCase):
    def test_a_file_is_read_whole(self):
        data, session = fetch(session=Session(Response(chunks=(b"OggS", b"\x00" * 10))))
        self.assertEqual(data, b"OggS" + b"\x00" * 10)
        self.assertEqual(session.asked[0][0], URL)
        self.assertIs(session.asked[0][1].get("allow_redirects"), False)

    def test_only_https_is_fetched(self):
        for url in ("http://a.oneme.ru/f", "file:///etc/passwd", "ftp://x/y", "https:///nohost", "", None):
            session = Session()
            with self.assertRaises(media.MediaError, msg=url):
                asyncio.run(media.fetch(url, session_factory=lambda: session))
            self.assertEqual(session.asked, [], url)

    def test_a_file_over_the_limit_is_cut_off_while_reading_without_a_size(self):
        response = Response(chunks=[b"x" * MB] * 50)
        with self.assertRaises(media.MediaError) as caught:
            fetch(session=Session(response), limit=3 * MB)
        self.assertEqual(caught.exception.code, "too_big")
        self.assertLessEqual(response.content.read, 4, "reading stops at the limit")

    def test_a_file_that_says_it_is_too_big_is_not_read(self):
        response = Response(chunks=[b"x"], length=50 * MB)
        with self.assertRaises(media.MediaError) as caught:
            fetch(session=Session(response), limit=3 * MB)
        self.assertEqual(caught.exception.code, "too_big")
        self.assertEqual(response.content.read, 0)

    def test_anything_but_200_is_a_failure(self):
        for status in (206, 301, 302, 403, 404, 500):
            with self.assertRaises(media.MediaError, msg=status) as caught:
                fetch(session=Session(Response(status=status)))
            self.assertEqual(caught.exception.code, status)

    @unittest.skipIf(sys.version_info < (3, 12), "tracemalloc of 3.11 overcounts a bytearray growing in place: a "
                     "bare `+=` loop of 16 MB shows a 97 MB peak there, while the process grows by the file's size "
                     "(checked 02.12.2026 with ru_maxrss); the sidecar venv runs 3.14")
    def test_a_file_is_held_once_in_memory_while_read(self):
        """0.6.0 fetches documents up to 50 MB on a server shared with the agent: the peak is about the
        file's size, not twice it (chunks kept and then joined into a copy)."""
        response = Response()
        response.content = FreshContent(MB, 16)
        tracemalloc.start()
        try:
            data, _ = fetch(session=Session(response), limit=20 * MB)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(data), 16 * MB)
        self.assertEqual(bytes(data[:3]), b"xxx")
        self.assertLess(peak, 1.5 * 16 * MB)

    def test_a_failure_never_carries_the_url(self):
        for error in (OSError(f"cannot connect to {URL}"), asyncio.TimeoutError(), ValueError(URL)):
            with self.assertRaises(media.MediaError) as caught:
                fetch(session=Session(error=error))
            self.assertNotIn("SECRET-SIGNATURE", str(caught.exception))
            self.assertNotIn("oneme", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__)


class VoiceWireFormatTest(unittest.TestCase):
    def test_a_voice_post_is_plain_into_the_topic_with_its_length(self):
        self.assertEqual(telegram_mod.voice_fields(-100, "👤 Олег · личный\n🎤 1:02", 42, 62),
                         {"chat_id": "-100", "caption": "👤 Олег · личный\n🎤 1:02", "message_thread_id": "42",
                          "duration": "62"})
        self.assertEqual(telegram_mod.voice_fields(-100, "x", None, None), {"chat_id": "-100", "caption": "x"})


if __name__ == "__main__":
    unittest.main()
