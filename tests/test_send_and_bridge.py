"""Requirements for the confirmation path and the bridge hook (0.2.0 probe build).

Sending (by the agent):
- only an allowed person in a direct chat with the bot gets the max_* tools at all;
- the exact text is shown in the chat before anything can be confirmed;
- a send needs a real human "yes" to *that* draft: Hermes' own gate passing (yolo, auto-approve,
  a saved rule) is not enough, a "yes" to another draft is not enough, and one "yes" is one send;
- a new draft cancels the previous one; drafts expire; another session cannot use them.

Bridge (no model):
- a reply in the bridge topic to a bridge message never reaches the model, whoever wrote it and
  even when the hook fails;
- everything else in Hermes flows as usual.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from _helpers import FakeCtx, load_plugin

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
hooks = sys.modules[f"{plugin.__name__}.max_messenger.hooks"]
gate = sys.modules[f"{plugin.__name__}.max_messenger.gate"]
drafts_mod = sys.modules[f"{plugin.__name__}.max_messenger.drafts"]

OWNER = "42"
_TMP = tempfile.TemporaryDirectory()


def tearDownModule():
    _TMP.cleanup()
DM = {"platform": "telegram", "chat_type": "dm", "actor_id": OWNER, "session_key": "s1", "cron": ""}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Harness:
    def __init__(self, settings=None, post_ok=True, facts=None):
        self.settings = FakeCtx({"send_enabled": True, "gateway_actor_ids": [OWNER], **(settings or {})})
        self.clock = Clock()
        self.drafts = drafts_mod.Drafts(clock=self.clock)
        self.posted = []
        self.post_ok = post_ok
        self.facts = dict(facts or DM)
        self.data_dir = Path(_TMP.name)
        self.handlers = tools.make_handlers(lambda: self.data_dir, self.settings.get_config,
                                            drafts=self.drafts, post_message=self._post,
                                            facts=lambda: self.facts)
        self.hooks = hooks.make_hooks(lambda: self.data_dir, self.settings.get_config,
                                      drafts=self.drafts, facts=lambda: self.facts)

    def _post(self, text):
        self.posted.append(text)
        return {"ok": self.post_ok, "delivered": self.post_ok}

    def draft(self, text="Привет! *bold* <tag> & `code` https://example.com/x?y=1", chat_id=7):
        return json.loads(self.handlers["max_send_draft"]({"chat_id": chat_id, "text": text}))

    def hook(self, draft_id):
        return self.hooks["pre_tool_call"](tool_name="max_send_confirm", args={"draft_id": draft_id}, task_id="t")

    def answer(self, draft_id, choice):
        self.hooks["post_approval_response"](pattern_key=f"plugin_rule:max_send:{draft_id}", choice=choice,
                                             tool_call_id="call_1")

    def confirm(self, draft_id):
        return json.loads(self.handlers["max_send_confirm"]({"draft_id": draft_id}))


class GateTest(unittest.TestCase):
    def test_only_an_allowed_person_in_a_dm_passes(self):
        cfg = FakeCtx({"gateway_actor_ids": [OWNER]}).get_config
        self.assertIsNone(gate.refusal(DM, cfg))
        cases = {
            "no_session_context": None,
            "cron": {**DM, "cron": "1"},
            "surface_not_allowed": {**DM, "platform": "cli"},
            "not_dm": {**DM, "chat_type": "forum"},
            "actor_not_allowed": {**DM, "actor_id": "43"},
            "no_session": {**DM, "session_key": ""},
        }
        for reason, facts in cases.items():
            self.assertEqual(gate.refusal(facts, cfg), reason)
        self.assertEqual(gate.refusal({**DM, "actor_id": ""}, cfg), "actor_not_allowed")
        self.assertEqual(gate.refusal(DM, FakeCtx({}).get_config), "actor_not_allowed")

    def test_refused_context_gets_nothing_and_nothing_is_posted(self):
        h = Harness(facts={**DM, "chat_type": "group"})
        for name in ("max_me", "max_chats", "max_send_draft"):
            args = {"chat_id": 7, "text": "x"} if name == "max_send_draft" else {}
            self.assertEqual(json.loads(h.handlers[name](args))["status"], "refused", name)
        self.assertEqual(h.posted, [])
        self.assertEqual(h.hook("whatever")["action"], "block")


class ConfirmTest(unittest.TestCase):
    def test_preview_shows_the_exact_text_and_the_hook_asks_with_a_key_of_this_draft(self):
        h = Harness()
        text = "Привет! *bold* <tag> & `code` https://example.com/x?y=1"
        result = h.draft(text)
        self.assertEqual(result["status"], "draft_ready")
        self.assertEqual(len(h.posted), 1)
        self.assertTrue(h.posted[0].endswith(text))
        verdict = h.hook(result["draft_id"])
        self.assertEqual(verdict["action"], "approve")
        self.assertEqual(verdict["rule_key"], f"max_send:{result['draft_id']}")
        self.assertLessEqual(len(verdict["message"]), 400)
        self.assertNotEqual(h.draft()["draft_id"], result["draft_id"])

    def test_gate_passing_without_a_human_answer_does_not_confirm(self):
        # yolo, approvals.mode: off, a saved rule: Hermes approves before asking anyone,
        # so post_approval_response never fires and the handler runs anyway.
        h = Harness()
        draft_id = h.draft()["draft_id"]
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")

    def test_one_human_yes_is_one_confirmation(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "probe_confirmed")
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.hook(draft_id)["action"], "block")

    def test_session_and_always_count_for_this_draft_only(self):
        for choice in ("session", "always"):
            h = Harness()
            first = h.draft()["draft_id"]
            h.answer(first, choice)
            self.assertEqual(h.confirm(first)["status"], "probe_confirmed", choice)
            second = h.draft()["draft_id"]
            self.assertEqual(h.hook(second)["action"], "approve", choice)
            self.assertEqual(h.confirm(second)["status"], "not_confirmed", choice)

    def test_no_deny_timeout_or_cancel_confirms(self):
        for choice in ("deny", "timeout", "cancelled", "notify_failed", ""):
            h = Harness()
            draft_id = h.draft()["draft_id"]
            h.answer(draft_id, choice)
            self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed", choice)

    def test_a_yes_to_another_key_does_not_confirm_this_draft(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.hooks["post_approval_response"](pattern_key="plugin_rule:tirith:x", choice="once")
        h.hooks["post_approval_response"](pattern_key="plugin_rule:max_send:" + "0" * 16, choice="once")
        h.hooks["post_approval_response"](pattern_key=draft_id, choice="once")
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")

    def test_new_draft_cancels_the_old_one(self):
        h = Harness()
        old = h.draft()["draft_id"]
        new = h.draft("second")["draft_id"]
        self.assertEqual(h.hook(old)["action"], "block")
        h.answer(old, "once")
        self.assertEqual(h.confirm(old)["status"], "not_confirmed")
        self.assertEqual(h.hook(new)["action"], "approve")

    def test_other_session_cannot_use_the_draft(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.facts = {**DM, "session_key": "s2"}
        self.assertEqual(h.hook(draft_id)["action"], "block")
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")

    def test_expired_draft_cannot_be_confirmed(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.clock.now += drafts_mod.DRAFT_TTL_SECONDS + 1
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.hook(draft_id)["action"], "block")

    def test_failed_preview_leaves_nothing_to_confirm(self):
        h = Harness(post_ok=False)
        result = h.draft()
        self.assertEqual(result["status"], "preview_failed")
        self.assertNotIn("draft_id", result)
        self.assertEqual(h.drafts._by_id, {})

    def test_preview_limit_is_3000_utf16_units(self):
        h = Harness()
        overhead = tools.utf16_len(tools.preview_text("0" * 16, 7, ""))
        exact = "😀" * ((3000 - overhead) // 2) + "a" * ((3000 - overhead) % 2)
        self.assertEqual(tools.utf16_len(tools.preview_text("0" * 16, 7, exact)), 3000)
        self.assertEqual(h.draft(exact)["status"], "draft_ready")
        self.assertTrue(h.posted[-1].endswith(exact))
        self.assertEqual(h.draft(exact + "a")["status"], "too_long")
        self.assertEqual(len(h.posted), 1)

    def test_sending_off_blocks_everything(self):
        h = Harness(settings={"send_enabled": False})
        self.assertEqual(h.draft()["status"], "send_disabled")
        self.assertEqual(h.confirm("x")["status"], "send_disabled")
        self.assertEqual(h.hook("x")["action"], "block")
        self.assertEqual(h.posted, [])

    def test_turning_sending_off_stops_a_draft_made_before(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.settings.settings["send_enabled"] = False
        self.assertEqual(h.hook(draft_id)["action"], "block")
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "send_disabled")

    def test_hook_ignores_other_tools(self):
        h = Harness()
        for name in ("terminal", "max_me", "max_send_draft", "send_message"):
            self.assertIsNone(h.hooks["pre_tool_call"](tool_name=name, args={}, task_id="t"), name)


def event(chat_id="-100", thread_id="5", user_id=OWNER, reply_to="900", text="ok"):
    source = SimpleNamespace(chat_id=chat_id, thread_id=thread_id, user_id=user_id)
    return SimpleNamespace(source=source, reply_to_message_id=reply_to, text=text, media_urls=[],
                           reply_to_is_own_message=True, message_id="901")


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        (self.data_dir / hooks.BRIDGE_IDS_FILE).write_text(json.dumps({"message_ids": [900]}), encoding="utf-8")
        bridge = {"enabled": True, "chat_id": "-100", "thread_id": "5", "allowed_user_ids": [OWNER]}
        self.settings = FakeCtx({"bridge": bridge})
        self.hook = hooks.make_hooks(lambda: self.data_dir, self.settings.get_config,
                                     drafts=drafts_mod.Drafts())["pre_gateway_dispatch"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_reply_to_a_bridge_message_never_reaches_the_model(self):
        self.assertEqual(self.hook(event=event())["action"], "skip")
        self.assertEqual(self.hook(event=event(user_id="43"))["action"], "skip")

    def test_everything_else_flows_as_usual(self):
        for e in (event(chat_id="-200"), event(thread_id="6"), event(thread_id=None),
                  event(reply_to=None), event(reply_to="899"), SimpleNamespace()):
            self.assertIsNone(self.hook(event=e))

    def test_disabled_bridge_takes_nothing(self):
        self.settings.settings["bridge"]["enabled"] = False
        self.assertIsNone(self.hook(event=event()))

    def test_a_failure_inside_the_bridge_topic_still_keeps_the_reply_from_the_model(self):
        (self.data_dir / hooks.BRIDGE_IDS_FILE).write_text('{"message_ids": [9', encoding="utf-8")
        self.assertEqual(self.hook(event=event())["action"], "skip")


if __name__ == "__main__":
    unittest.main()
