"""Requirements for the Telegram side of photos and files from MAX (0.6.0), against the real aiohttp.

What a person relies on:
- a document lands in the topic under its name as the person wrote it (Cyrillic, spaces), not as
  percent codes;
- Telegram that could not even be connected to (a connection timeout, a refused connection) is "not
  reached": the bridge keeps the post and tries again later, nothing is lost;
- a request that went out and got no answer in time is "may have landed" (`timed_out`): the bridge
  posts nothing more for it.

aiohttp comes only with the sidecar venv, so these run there (`<venv>/bin/python -m unittest`) and are
skipped where it is missing (the first, stdlib-only run of CI). The HTTP session is a stand-in that raises aiohttp's
own exceptions or keeps the form it was given; the form is then serialised by aiohttp itself.
"""
import asyncio
import unittest

from _helpers import sidecar_module

try:
    import aiohttp
except ImportError:  # stdlib-only test run
    aiohttp = None

telegram_mod = sidecar_module("telegram")
contract = sidecar_module("contract")


class Body:
    def __init__(self):
        self.buf = bytearray()

    async def write(self, data):
        self.buf += bytes(data)

    async def write_eof(self, *args):
        pass

    async def drain(self):
        pass

    def enable_compression(self, *args, **kwargs):
        pass

    def enable_chunking(self):
        pass


class Answer:
    status = 200

    async def json(self, content_type=None):
        return {"ok": True, "result": {"message_id": 77}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Session:
    def __init__(self, error=None):
        self.error, self.forms = error, []

    def post(self, url, data=None, json=None, timeout=None):
        if self.error is not None:
            raise self.error
        self.forms.append(data)
        return Answer()

    async def close(self):
        pass


@unittest.skipIf(aiohttp is None, "aiohttp comes with the sidecar venv only")
class UploadTest(unittest.TestCase):
    def client(self, session):
        t = telegram_mod.Telegram("123:SECRET-BOT-TOKEN")
        t._session = session
        return t

    def test_a_document_keeps_its_name_as_written(self):
        session = Session()
        message_id = asyncio.run(self.client(session).send_document(-100, b"%PDF-1.7", "Резюме Иванова.pdf",
                                                                    "👤 Олег · личный", thread_id=42))
        self.assertEqual(message_id, 77)
        body = Body()
        asyncio.run(session.forms[0]().write(body))
        disposition = [line for line in bytes(body.buf).split(b"\r\n") if b"filename" in line][0].decode()
        self.assertIn('filename="Резюме Иванова.pdf"', disposition)
        self.assertNotIn("%D0", disposition)

    def test_telegram_not_connected_to_is_not_reached_and_an_unanswered_request_may_have_landed(self):
        cases = ((aiohttp.ConnectionTimeoutError("connect"), False),
                 (OSError("refused"), False),
                 (aiohttp.SocketTimeoutError("read"), True),
                 (asyncio.TimeoutError(), True))
        for error, timed_out in cases:
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(contract.TelegramError) as caught:
                    asyncio.run(self.client(Session(error)).send_photo(-100, b"RIFF", "x", thread_id=42))
                self.assertIsNone(caught.exception.status)
                self.assertIs(caught.exception.timed_out, timed_out)
                self.assertNotIn("SECRET", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
