"""Requirement: what a person writes in a bridge topic reaches MAX character for character. PyMax 2.5.0 takes every
text as markdown and cannot be told not to ("5*6*7" goes as "567"); the adapter turns that off for one send.

Here the payload PyMax itself would put on the wire is checked, for a text and for a caption; a send of the agent
keeps its formatting, also when it runs at the same moment.

Runs where PyMax is installed (the sidecar's venv); skipped elsewhere, where the adapter cannot load anyway.
"""
import asyncio
import importlib.util
import types
import unittest

from _helpers import sidecar_module

HAS_PYMAX = importlib.util.find_spec("pymax") is not None
TEXTS = ("размер 5*6*7", "# 1 в списке", "> цитата\nи ответ", "__init__ и `код`", "[а](б) ~~в~~ **г**")


@unittest.skipUnless(HAS_PYMAX, "PyMax is installed only in the sidecar's venv")
class LiteralTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from pymax.api.messages.service import MessageService
        self.module = sidecar_module("max_adapter")
        self.service = MessageService(types.SimpleNamespace())
        self.wire = []
        test = self

        class Client:
            async def send_message(self, chat_id, text=None, reply_to=None, attachments=None):
                await asyncio.sleep(0)
                message, _ = await test.service._prepare_message(text, reply_to, None)
                test.wire.append((message.text, [e.type for e in message.elements]))
                return types.SimpleNamespace(model_dump=lambda: {"id": 1})
        self.adapter = self.module.MaxAdapter("unused", on_disconnect=None)
        self.adapter._client = Client()

    async def test_a_literal_text_goes_as_it_is_written(self):
        for text in TEXTS:
            await asyncio.wait_for(self.adapter.send_message(11, text, literal=True), 5)
        document = {"kind": "document", "data": b"PDF", "name": "f.pdf", "duration": None}
        await asyncio.wait_for(self.adapter.send_message(11, "чек *5*", attachment=document, literal=True), 5)
        self.assertEqual(self.wire, [(text, []) for text in (*TEXTS, "чек *5*")])

    async def test_a_send_of_the_agent_keeps_its_formatting(self):
        await asyncio.gather(*(asyncio.wait_for(self.adapter.send_message(11, "*да*", literal=literal), 5)
                               for literal in (True, False, True)))
        self.assertEqual(sorted(self.wire), [("*да*", []), ("*да*", []), ("да", ["EMPHASIZED"])])
        self.assertEqual(self.module.MaxAdapter.canonical("*да*")[0], "да")


if __name__ == "__main__":
    unittest.main()
