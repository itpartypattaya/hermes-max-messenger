"""Requirement for PyMax 2.5.0 bug #116 (open since 30.11.2026), owner's decision 03.12.2026: patch it now.

What a person relies on: one sticker sent from a third-party MAX app, without its `time`, as the last message of
any chat must not keep the sidecar from signing in (PyMax reads the last messages of all chats at login, and
`StickerAttachment.time` is required there). The login answer with such a sticker is read, the sticker keeps
the rest of its fields, and a sticker that has its `time` keeps it.

Runs where PyMax is installed (the sidecar's venv); skipped elsewhere, where the adapter cannot load anyway.
"""
import importlib.util
import unittest

from _helpers import sidecar_module

HAS_PYMAX = importlib.util.find_spec("pymax") is not None
STICKER = {"_type": "STICKER", "url": "https://sticker.example/1.webp", "stickerId": 7, "width": 128, "height": 128,
           "stickerType": "STATIC", "audio": False}


def message(sticker, mid=1):
    return {"id": mid, "sender": 2, "text": "", "time": 1_700_000_000_000, "type": "USER", "attaches": [sticker]}


@unittest.skipUnless(HAS_PYMAX, "PyMax is installed only in the sidecar's venv")
class StickerWithoutTimeTest(unittest.TestCase):
    def setUp(self):
        sidecar_module("max_adapter")  # loading the adapter applies the fix, as in the running sidecar
        from pymax.types.domain.chat import Chat
        from pymax.types.domain.login import LoginResponse
        from pymax.types.domain.message import Message
        self.Chat, self.LoginResponse, self.Message = Chat, LoginResponse, Message

    def test_a_login_answer_with_a_sticker_without_time_is_read(self):
        answer = self.LoginResponse.model_validate({"messages": {"5": [message(STICKER)]}, "chats": []})
        sticker = answer.messages[5][0].attaches[0]
        self.assertEqual((sticker.sticker_id, sticker.time), (7, 0))

    def test_an_incoming_message_and_a_chat_with_such_a_sticker_are_read(self):
        self.assertEqual(self.Message.model_validate(message(STICKER)).attaches[0].sticker_id, 7)
        chat = {"id": 5, "type": "DIALOG", "lastMessage": message(STICKER)}
        try:
            self.Chat.model_validate(chat)
        except Exception as exc:  # a chat may need more fields; it must not be the sticker that stops it
            self.assertNotIn("time", str(exc).split("STICKER", 1)[-1][:200], exc)

    def test_a_sticker_with_its_time_keeps_it(self):
        found = self.Message.model_validate(message({**STICKER, "time": 1_700_000_000_123}))
        self.assertEqual(found.attaches[0].time, 1_700_000_000_123)


if __name__ == "__main__":
    unittest.main()
