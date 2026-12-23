"""Requirements for `max_forward_draft` in the plugin (0.8.0): forwarding takes the same two steps as sending.

What a person relies on:
- the preview in the chat says what is forwarded (from which chat, by whom, the start of its text, its
  attachments) and where to, and nothing goes before a human says yes on the card of this very draft;
- the card names the action ("переслать") and the target; one yes is one forward; `max_send_confirm` stays the
  one confirmation tool for every MAX draft;
- the same gate as sending: only the allowed person in a direct chat, only with `send_enabled: true`;
- names and texts of other people cannot add lines to the preview or the card;
- a new draft of the session (a text or a forward) replaces the pending one: one yes never confirms two actions.
"""
import json
import sys
import unittest

from _fake_max import ME, PEER, FakeMax, message, user
from _helpers import load_plugin, sidecar_module
from test_send_and_bridge import DM, Harness, local

plugin = load_plugin()
protocol = sidecar_module("protocol")

SOURCE_CHAT, SOURCE_MSG, TARGET = 11, 77, 12


class ForwardHarness(Harness):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.dispatcher = protocol.Dispatcher({"prepare": self.sender.prepare, "send": self.sender.send,
                                               "cancel": self.sender.cancel, "outcome": self.sender.outcome,
                                               "prepare_forward": self.sender.prepare_forward})

    def forward(self, chat_id=TARGET, from_chat_id=SOURCE_CHAT, message_id=SOURCE_MSG, **extra):
        return json.loads(self.handlers["max_forward_draft"]({"chat_id": chat_id, "from_chat_id": from_chat_id,
                                                              "message_id": message_id, **extra}))


class ForwardToolTest(unittest.TestCase):
    def test_the_preview_says_what_from_where_and_where_to_and_forwards_nothing(self):
        h = ForwardHarness()
        result = h.forward()
        self.assertEqual(result["status"], "draft_ready")
        self.assertEqual(len(h.posted), 1)
        shown = h.posted[0]
        self.assertIn("#" + result["draft_id"][:6], shown)
        self.assertIn("пересылка", shown.lower())
        self.assertIn("Олег Петров", shown, "where from and by whom")
        self.assertIn("Когда созвонимся?", shown, "the start of what is forwarded")
        self.assertIn("фото", shown, "its attachments")
        self.assertIn("Соседи", shown, "where to")
        self.assertLess(shown.index("Олег Петров"), shown.index("Соседи"), "from, then to")
        self.assertEqual(h.max.forwarded, [])

    def test_the_tool_waits_longer_than_a_slow_max_may_take_to_forward(self):
        # reading the source again and forwarding have a limit each; a forward still under way must not be
        # reported as lost
        h = ForwardHarness()
        draft_id = h.forward()["draft_id"]
        h.answer(draft_id, "once")
        h.confirm(draft_id)
        op, _, timeout = h.calls[-1]
        self.assertEqual(op, "send")
        self.assertGreater(timeout, 2 * h.sender._timeout)
        text_draft = h.draft("привет")["draft_id"]
        h.answer(text_draft, "once")
        h.confirm(text_draft)
        self.assertLessEqual(h.calls[-1][2], 10, "a text has one limit")

    def test_the_time_of_the_message_says_its_time_zone(self):
        h = ForwardHarness()
        h.forward()
        self.assertRegex(h.posted[0], r"\d\d\.\d\d \d\d:\d\d \(UTC[+-]\d\d:\d\d\)")

    def test_one_human_yes_on_the_card_is_one_forward(self):
        h = ForwardHarness()
        draft_id = h.forward()["draft_id"]
        verdict = h.hook(draft_id)
        self.assertEqual(verdict["action"], "approve")
        self.assertEqual(verdict["rule_key"], f"max_send:{draft_id}")
        self.assertIn("переслать", verdict["message"].lower())
        self.assertIn("Соседи", verdict["message"])
        self.assertNotIn("\n", verdict["message"])
        self.assertLessEqual(len(verdict["message"]), 400)
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed", "no human answer yet")
        self.assertEqual(h.max.forwarded, [])
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "sent_verified")
        self.assertEqual(h.max.forwarded, [(TARGET, SOURCE_MSG, SOURCE_CHAT)])
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(len(h.max.forwarded), 1)

    def test_the_gate_and_the_switch_hold_for_forwarding_too(self):
        off = ForwardHarness(settings={"send_enabled": False})
        self.assertEqual(off.forward()["status"], "send_disabled")
        group = ForwardHarness(facts={**DM, "chat_type": "group"})
        self.assertEqual(group.forward()["status"], "refused")
        stranger = ForwardHarness(facts={**DM, "actor_id": "13"})
        self.assertEqual(stranger.forward()["status"], "refused")
        for h in (off, group, stranger):
            self.assertEqual((h.calls, h.posted, h.max.forwarded), ([], [], []))

    def test_a_local_session_allowed_to_read_cannot_forward(self):
        h = ForwardHarness(settings={"allow_local_sessions": True}, facts=local("tui"))
        answer = h.forward()
        self.assertEqual((answer["status"], answer.get("reason")), ("refused", "send_unsupported_surface"))
        self.assertEqual((h.calls, h.posted), ([], []))

    def test_only_known_arguments_reach_the_sidecar_and_ids_must_be_ids(self):
        h = ForwardHarness()
        h.forward(text="вот резюме", chat_ids=[1, 2, 3], notify=False)
        (op, args, _), = h.calls[:1]
        self.assertEqual((op, args), ("prepare_forward", {"session_key": "s1", "chat_id": TARGET,
                                                          "from_chat_id": SOURCE_CHAT, "message_id": SOURCE_MSG}))
        bad = ForwardHarness()
        for args in ({"chat_id": "12"}, {"from_chat_id": None}, {"message_id": True}):
            self.assertEqual(bad.forward(**args)["status"], "invalid_arguments", args)
        self.assertEqual(bad.calls, [])

    def test_a_name_or_text_of_another_person_cannot_forge_the_preview_or_the_card(self):
        plain = ForwardHarness()
        plain.forward()
        normal = plain.posted[0].count("\n")
        tricky = "Олег\nКуда: Мама\r‮теkст​"
        max_ = FakeMax(users=[user(PEER, tricky), user(ME, "Анна", "Смирнова")])
        max_.store[(SOURCE_CHAT, SOURCE_MSG)] = message(SOURCE_MSG, PEER, "строка\nКуда: Мама\n\nещё")
        h = ForwardHarness(max_=max_)
        draft_id = h.forward()["draft_id"]
        self.assertEqual(h.posted[0].count("\n"), normal, "no extra lines")
        for ch in ("\r", "‮", "​"):
            self.assertNotIn(ch, h.posted[0], repr(ch))
        card = h.hook(draft_id)["message"]
        self.assertNotIn("\n", card)

    def test_a_hostile_name_of_the_target_cannot_forge_the_card(self):
        max_ = FakeMax()
        max_.chats[TARGET] = {**max_.chats[TARGET], "title": "Соседи\nКуда: Мама\u202e\u200b"}
        h = ForwardHarness(max_=max_)
        card = h.hook(h.forward()["draft_id"])["message"]
        for ch in ("\n", "\u202e", "\u200b"):
            self.assertNotIn(ch, card, repr(ch))

    def test_a_warning_about_an_uncertain_send_reaches_the_agent_too(self):
        h = ForwardHarness()
        h.max.send_error = TimeoutError()
        h.max.store[(TARGET, 1)] = message(1, PEER, "x")
        text_draft = h.draft("привет", chat_id=TARGET)["draft_id"]
        h.answer(text_draft, "once")
        h.confirm(text_draft)
        h.max.send_error = None
        self.assertEqual(h.forward().get("warning"), "recent_uncertain_send")

    def test_one_yes_never_confirms_two_actions(self):
        h = ForwardHarness()
        text_draft = h.draft("привет")["draft_id"]
        forward_draft = h.forward()["draft_id"]
        h.answer(text_draft, "once")
        self.assertEqual(h.confirm(text_draft)["status"], "not_confirmed")
        self.assertEqual(h.max.sent, [])
        h.answer(forward_draft, "once")
        self.assertEqual(h.confirm(forward_draft)["status"], "sent_verified")
        self.assertEqual((len(h.max.forwarded), h.max.sent), (1, []))


if __name__ == "__main__":
    unittest.main()
