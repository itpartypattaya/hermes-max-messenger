"""Requirements for forwarding a MAX message by button, sidecar side (0.8.0).

What a person relies on ("forward the candidate's CV to the client Olga"):
- the draft says where the message comes from (chat, sender, time, the start of its text, its attachments) and
  where it goes, so a CV never reaches the wrong client unseen; only whitelisted fields leave;
- it is forwarded at most once per draft, to the one chat of the draft, and checked by reading back: a new
  message of the account in that chat whose FORWARD link points at the very source message, else
  `sent_unverified`; a forward that may have reached MAX without an id is `unknown`; neither is repeated;
- a draft is good for its own session only; a source message or a chat MAX does not have gives no draft;
- the journal holds states and ids, never a text.
"""
import asyncio
import json
import unittest

from _fake_max import PEER, FakeMax, message
from _helpers import sidecar_module
from test_sidecar_send import Base, run

contract = sidecar_module("contract")

SOURCE_CHAT, SOURCE_MSG, TARGET = 11, 77, 12


class ForwardBase(Base):
    def forward(self, session="s1", chat_id=TARGET, from_chat_id=SOURCE_CHAT, message_id=SOURCE_MSG, **extra):
        return run(self.sender.prepare_forward({"session_key": session, "chat_id": chat_id,
                                                "from_chat_id": from_chat_id, "message_id": message_id, **extra}))


class PrepareForwardTest(ForwardBase):
    def test_the_draft_says_where_from_what_and_where_to_and_forwards_nothing(self):
        answer = self.forward()
        self.assertEqual((answer["ok"], answer["status"], answer["kind"]), (True, "draft_ready", "forward"))
        self.assertEqual(answer["chat"], {"chat_id": TARGET, "type": "CHAT", "title": "Соседи", "participants": 3})
        source = answer["source"]
        self.assertEqual((source["chat_id"], source["title"], source["type"]), (SOURCE_CHAT, "Олег Петров", "DIALOG"))
        self.assertEqual((source["message_id"], source["sender_name"]), (SOURCE_MSG, "Олег Петров"))
        self.assertTrue(source["text"].startswith("Когда созвонимся?"))
        self.assertEqual(source["attachments"], ["PHOTO"])
        self.assertEqual(source["time"], 1_700_000_000_000)
        self.assertEqual(self.max.forwarded, [])
        self.assertEqual(self.states(answer["draft_id"]), ["prepared"])

    def test_only_whitelisted_fields_leave_and_a_long_text_is_cut(self):
        self.max.store[(SOURCE_CHAT, 78)] = message(78, PEER, "я" * 1000)
        answer = self.forward(message_id=78)
        self.assertLessEqual(set(answer), {"ok", "status", "draft_id", "expires_in", "kind", "chat", "source",
                                           "warning"})
        self.assertLessEqual(set(answer["source"]), {"chat_id", "type", "title", "message_id", "sender_name",
                                                     "time", "text", "attachments"})
        self.assertLessEqual(len(answer["source"]["text"]), 121)
        wire = json.dumps(answer, ensure_ascii=False)
        for secret in ("https://", "SECRET-TOKEN", "79991234567"):
            self.assertNotIn(secret, wire)

    def test_wrong_arguments_are_refused_before_max_is_asked(self):
        good = {"session_key": "s1", "chat_id": TARGET, "from_chat_id": SOURCE_CHAT, "message_id": SOURCE_MSG}
        for bad in ({**good, "session_key": ""}, {**good, "chat_id": "12"}, {**good, "from_chat_id": True},
                    {**good, "message_id": "77"}, {**good, "message_id": 0},
                    {k: v for k, v in good.items() if k != "from_chat_id"}):
            self.assertEqual(run(self.sender.prepare_forward(bad))["status"], "invalid_arguments", bad)
        self.assertEqual(self.max.calls, [])

    def test_a_source_or_target_max_does_not_have_gives_no_draft(self):
        self.assertEqual(self.forward(message_id=999)["status"], "message_not_found")
        self.assertEqual(self.forward(from_chat_id=99)["status"], "message_not_found")
        self.assertEqual(self.forward(chat_id=99)["status"], "chat_not_found")
        self.assertFalse(self.path.exists(), "nothing was prepared")


class SendForwardTest(ForwardBase):
    def test_one_forward_of_the_very_message_to_the_one_chat_checked_by_reading_back(self):
        draft_id = self.forward()["draft_id"]
        answer = self.send(draft_id)
        self.assertEqual(answer["status"], "sent_verified")
        self.assertEqual(self.max.forwarded, [(TARGET, SOURCE_MSG, SOURCE_CHAT)])
        self.assertEqual(self.max.sent, [], "a forward is not a text send")
        self.assertEqual(self.send(draft_id)["status"], "sent_verified", "a second call reads the outcome")
        self.assertEqual(len(self.max.forwarded), 1)
        self.assertEqual(self.states(draft_id), ["prepared", "started", "sent", "sent_verified"])
        self.assertNotIn("созвонимся", self.path.read_text(encoding="utf-8"))

    def test_a_copy_without_its_link_to_the_source_is_unverified(self):
        self.max.drop_forward_link = True
        draft_id = self.forward()["draft_id"]
        self.assertEqual(self.send(draft_id)["status"], "sent_unverified")

    def test_a_copy_linked_to_another_message_is_unverified(self):
        self.max.store[(SOURCE_CHAT, 79)] = message(79, PEER, "другое")
        draft_id = self.forward()["draft_id"]
        real = self.max.forward_message

        async def wrong(chat_id, message_id, source_chat_id):
            return await real(chat_id, 79, source_chat_id)

        self.max.forward_message = wrong
        self.assertEqual(self.send(draft_id)["status"], "sent_unverified")

    def test_a_forward_that_may_have_reached_max_is_unknown_and_never_repeated(self):
        self.max.send_error = asyncio.TimeoutError()
        draft_id = self.forward()["draft_id"]
        self.assertEqual(self.send(draft_id)["status"], "unknown")
        self.max.send_error = None
        self.assertEqual(self.send(draft_id)["status"], "unknown")
        self.assertEqual(len(self.max.forwarded), 1)

    def test_an_explicit_refusal_of_max_is_failed_before_send(self):
        self.max.send_error = contract.NotSent()
        draft_id = self.forward()["draft_id"]
        self.assertEqual(self.send(draft_id)["status"], "failed_before_send")

    def test_another_session_cannot_forward(self):
        draft_id = self.forward()["draft_id"]
        self.assertEqual(self.send(draft_id, session="s2")["status"], "draft_unknown")
        self.assertEqual(self.max.forwarded, [])

    def test_a_message_edited_after_the_preview_is_not_forwarded(self):
        # review: the human said yes to what the preview showed, not to what the message says now
        draft_id = self.forward()["draft_id"]
        self.max.store[(SOURCE_CHAT, SOURCE_MSG)] = {**self.max.store[(SOURCE_CHAT, SOURCE_MSG)],
                                                     "text": "Другой текст", "status": "EDITED"}
        self.assertEqual(self.send(draft_id)["status"], "source_changed")
        self.assertEqual(self.max.forwarded, [])

    def test_a_deleted_message_gives_no_draft(self):
        self.max.store[(SOURCE_CHAT, SOURCE_MSG)] = {**self.max.store[(SOURCE_CHAT, SOURCE_MSG)], "status": "REMOVED"}
        self.assertEqual(self.forward()["status"], "message_not_found")

    def test_the_outcome_of_a_bridge_record_is_not_handed_to_the_model(self):
        # review: `max_status {draft_id: "tg:…"}` must not read the bridge's journal records
        self.path.write_text('{"key":"tg:1:2","state":"deleted","time":1,"source":"bridge","chat_id":5,'
                             '"max_message_id":9}\n', encoding="utf-8")
        sender = self.new_sender()
        self.assertEqual(run(sender.outcome({"draft_id": "tg:1:2"}))["status"], "draft_unknown")

    def test_a_new_draft_of_the_session_replaces_a_pending_forward(self):
        old = self.forward()["draft_id"]
        self.prepare()
        self.assertEqual(self.send(old)["status"], "superseded")
        self.assertEqual(self.max.forwarded, [])


if __name__ == "__main__":
    unittest.main()
