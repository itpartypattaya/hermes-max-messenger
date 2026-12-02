"""Requirements for the observer (0.9.1): what MAX tells this account about edits, deletions and read marks.

Why it exists: before the bridge mirrors edits and deletions in the topic (0.10.0) and marks a reply as read,
a few days of ordinary traffic must show that these events reach the account at all and what a read mark
means (owner's decision of 03.12.2026: no code for them before the data). What a person relies on:
- every edit, deletion and read mark is one line in the sidecar log, with codes only: no chat, message or user
  id, no time, no text, no name (systemd keeps the log);
- a read mark of the other person says whether it is equal to an own message's time, after the last own
  message of that chat, or before it; a message of another chat does not count;
- the account's own read mark says whether it came within 10 s of an own message in that chat: then MAX marks
  the chat read on sending, and the bridge need not do it;
- an own message counts once MAX took it (`sent`), whoever sent it: a reply from the topic or the agent; a
  message MAX refused does not count;
- a deletion of a range of messages (opcode 140, which PyMax does not dispatch) is counted too.

The adapter part runs where PyMax is installed (the sidecar's venv) and uses PyMax's own event models.
"""
import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from _fake_max import ME, PEER, FakeMax
from _helpers import sidecar_module

observe = sidecar_module("observe")
log = sidecar_module("log")
send = sidecar_module("send")
journal_mod = sidecar_module("journal")
contract = sidecar_module("contract")

HAS_PYMAX = importlib.util.find_spec("pymax") is not None
CHAT = 4242424
OTHER_CHAT = 5353535
MESSAGE = 6161616
T = 1_700_000_123_456
SECRET = "Секретный текст +79991234567 https://max.example/join/xyz"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class LogCase(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.addCleanup(log.reset)
        log.configure(self.stream)
        self.clock = Clock()
        saved = observe.observer
        self.addCleanup(setattr, observe, "observer", saved)
        observe.observer = observe.Observer(clock=self.clock)

    def seen(self):
        """The observer's lines, as the sidecar log keeps them."""
        records = [json.loads(line) for line in self.stream.getvalue().splitlines()]
        return [r["message"] for r in records if r["logger"] == "max_messenger.sidecar.observe"]


class ObserverTest(LogCase):
    def test_a_peer_mark_is_placed_against_own_messages_of_that_chat(self):
        obs = observe.observer
        obs.sent(CHAT, T)
        obs.sent(CHAT, T + 5000)
        obs.sent(OTHER_CHAT, T + 90_000)
        obs.read(CHAT, own=False, mark=T + 7000, unread=False)
        obs.read(CHAT, own=False, mark=T, unread=False)
        obs.read(CHAT, own=False, mark=T + 1000, unread=False)
        obs.read(CHAT + 1, own=False, mark=T + 99_000, unread=False)
        self.assertEqual(self.seen(), [
            "observe read by=peer unread=no mark=after_last_send",
            "observe read by=peer unread=no mark=equals_send",
            "observe read by=peer unread=no mark=before_last_send",
            "observe read by=peer unread=no mark=no_send",
        ])

    def test_an_own_mark_says_whether_it_came_soon_after_an_own_message(self):
        obs = observe.observer
        obs.sent(CHAT, T)
        self.clock.now += 8
        obs.read(CHAT, own=True, mark=T, unread=False)
        self.clock.now += 5
        obs.read(CHAT, own=True, mark=T, unread=False)
        obs.read(OTHER_CHAT, own=True, mark=T, unread=True)
        self.assertEqual(self.seen(), [
            "observe read by=self unread=no mark=equals_send soon=yes",
            "observe read by=self unread=no mark=equals_send soon=no",
            "observe read by=self unread=yes mark=no_send soon=no",
        ])

    def test_edits_and_deletions_are_logged_by_whom_and_how_many(self):
        obs = observe.observer
        obs.edit(own=False)
        obs.edit(own=True)
        obs.delete(own=None, ids=3, ttl=False)
        obs.delete(own=False, ids=1, ttl=True)
        obs.delete_range()
        self.assertEqual(self.seen(), [
            "observe edit by=peer",
            "observe edit by=self",
            "observe delete by=unknown ids=many ttl=no",
            "observe delete by=peer ids=1 ttl=yes",
            "observe delete_range",
        ])

    def test_no_id_or_time_reaches_the_log(self):
        obs = observe.observer
        obs.sent(CHAT, T)
        obs.read(CHAT, own=False, mark=T + 7000, unread=False)
        out = self.stream.getvalue()
        for part in (str(CHAT), str(T)[:9], str(T + 7000)[:9]):
            self.assertNotIn(part, out)
        self.assertEqual(len(self.seen()), 1)

    def test_an_own_message_without_a_time_is_not_counted(self):
        observe.observer.sent(CHAT, None)
        observe.observer.sent(CHAT, "1700000123456")
        observe.observer.read(CHAT, own=False, mark=T, unread=False)
        self.assertEqual(self.seen(), ["observe read by=peer unread=no mark=no_send"])


class SendsAreCountedTest(LogCase):
    """`deliver` is the one way out for replies from the topic and for the agent's sends."""

    def deliver(self, max_):
        with tempfile.TemporaryDirectory() as tmp:
            sends = journal_mod.Journal(Path(tmp) / "journal.jsonl")
            return asyncio.run(send.deliver(max_, sends, "k" * 32, chat_id=11, text="hi", reply_to=None,
                                            canonical=max_.canonical("hi"), account_id=ME, timeout=5, fields={}))

    def test_a_message_max_took_is_an_own_message_for_later_marks(self):
        max_ = FakeMax()
        state, message_id = self.deliver(max_)
        self.assertEqual(state, "sent_verified")
        sent_time = max_.store[(11, message_id)]["time"]
        observe.observer.read(11, own=False, mark=sent_time, unread=False)
        self.assertEqual(self.seen(), ["observe read by=peer unread=no mark=equals_send"])

    def test_a_message_max_refused_is_not(self):
        max_ = FakeMax()
        max_.send_error = contract.NotSent()
        state, _ = self.deliver(max_)
        self.assertEqual(state, "failed_before_send")
        observe.observer.read(11, own=False, mark=1_700_000_000_000, unread=False)
        self.assertEqual(self.seen(), ["observe read by=peer unread=no mark=no_send"])


@unittest.skipUnless(HAS_PYMAX, "PyMax is installed only in the sidecar's venv")
class AdapterEventsTest(LogCase):
    """The adapter's handlers get PyMax's own event models, as PyMax 2.5.0 builds them from a frame."""

    def setUp(self):
        super().setUp()
        adapter_mod = sidecar_module("max_adapter")
        from pymax.protocol.models import InboundFrame
        from pymax.types import MessageDeleteEvent
        from pymax.types.domain import Message
        from pymax.types.events import MessageReadEvent
        self.Frame, self.Delete, self.Message, self.Read = InboundFrame, MessageDeleteEvent, Message, MessageReadEvent
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        async def gone():
            pass
        self.changes = []  # what reaches the bridge (0.10.0)
        self.adapter = adapter_mod.MaxAdapter(tmp.name, on_disconnect=gone, on_change=self.changes.append)
        self.adapter._client = SimpleNamespace(me=SimpleNamespace(contact=SimpleNamespace(id=ME)))

    def message(self, sender, status):
        return {"id": MESSAGE, "chatId": CHAT, "sender": sender, "text": SECRET, "time": T, "type": "USER",
                "status": status}

    def test_an_edit_by_the_other_person(self):
        asyncio.run(self.adapter._edited(self.Message.model_validate(self.message(PEER, "EDITED")), None))
        self.assertEqual(self.seen(), ["observe edit by=peer"])

    def test_a_deletion_that_carries_the_message_logs_no_text_and_no_id(self):
        event = self.Delete.model_validate({"chatId": CHAT, "message": self.message(PEER, "REMOVED")})
        self.assertEqual(event.message.text, SECRET)  # PyMax hands the deleted text over
        asyncio.run(self.adapter._deleted(event, None))
        self.assertEqual(self.seen(), ["observe delete by=peer ids=1 ttl=no"])
        out = self.stream.getvalue()
        for part in ("Секретный", "79991234567", "max.example", str(CHAT), str(MESSAGE)):
            self.assertNotIn(part, out)

    def test_a_deletion_of_several_messages_without_the_message(self):
        event = self.Delete.model_validate({"chatId": CHAT, "messageIds": [MESSAGE, MESSAGE + 1], "ttl": True})
        asyncio.run(self.adapter._deleted(event, None))
        self.assertEqual(self.seen(), ["observe delete by=unknown ids=many ttl=yes"])

    def test_an_edit_reaches_the_bridge_as_the_message_with_its_chat(self):
        asyncio.run(self.adapter._edited(self.Message.model_validate(self.message(PEER, "EDITED")), None))
        [change] = self.changes
        self.assertEqual(change["kind"], "edit")
        self.assertEqual((change["message"]["chat_id"], change["message"]["id"]), (CHAT, MESSAGE))
        self.assertEqual((change["message"]["sender"], change["message"]["text"]), (PEER, SECRET))

    def test_a_deletion_reaches_the_bridge_as_ids_only_without_the_deleted_text(self):
        event = self.Delete.model_validate({"chatId": CHAT, "message": self.message(PEER, "REMOVED")})
        asyncio.run(self.adapter._deleted(event, None))
        self.assertEqual(self.changes, [{"kind": "delete", "chat_id": CHAT, "message_ids": [MESSAGE], "ttl": False}])

    def test_a_deletion_of_several_messages_reaches_the_bridge_with_every_id(self):
        event = self.Delete.model_validate({"chatId": CHAT, "messageIds": [MESSAGE, MESSAGE + 1], "ttl": True})
        asyncio.run(self.adapter._deleted(event, None))
        self.assertEqual(self.changes, [{"kind": "delete", "chat_id": CHAT, "message_ids": [MESSAGE, MESSAGE + 1],
                                         "ttl": True}])

    def test_read_marks_of_the_other_person_and_of_the_account(self):
        observe.observer.sent(CHAT, T)
        for user, unread in ((PEER, False), (ME, False), (ME, True)):
            event = self.Read.model_validate({"setAsUnread": unread, "chatId": CHAT, "userId": user, "mark": T})
            asyncio.run(self.adapter._read(event, None))
        self.assertEqual(self.seen(), ["observe read by=peer unread=no mark=equals_send",
                                       "observe read by=self unread=no mark=equals_send soon=yes",
                                       "observe read by=self unread=yes mark=equals_send soon=yes"])

    def test_a_range_deletion_frame_is_counted_and_other_frames_are_not(self):
        asyncio.run(self.adapter._raw(self.Frame(opcode=140, payload={"chatId": CHAT}), None))
        asyncio.run(self.adapter._raw(self.Frame(opcode=128, payload={"chatId": CHAT}), None))
        self.assertEqual(self.seen(), ["observe delete_range"])


if __name__ == "__main__":
    unittest.main()
