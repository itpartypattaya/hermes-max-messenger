"""Requirements for sending from the agent (plan step 7) and for the bridge hook (0.2.0).

Sending (by the agent):
- only an allowed person in a direct chat with the bot can send (who may read: `GateTest`);
- before anything can be confirmed, the chat shows a preview in Russian: the draft number, where
  the text goes (a person's name, the chat type and id), what it answers, and the exact text; a
  name chosen by the other person cannot forge lines of the preview or of the confirmation card;
- a send needs a real human "yes" to *that* draft: Hermes' own gate passing (yolo, auto-approve,
  a saved rule) is not enough, a "yes" to another draft is not enough, and one "yes" is one send;
- a new draft cancels the previous one; drafts expire; another session cannot use them; a preview
  that did not reach the chat or is too long for it leaves nothing to send;
- when the sidecar's answer to a send is lost, the agent is told the outcome is unknown and not to
  send again.

Bridge (no model):
- a reply in the bridge topic to a bridge message never reaches the model, whoever wrote it and
  even when the hook fails;
- everything else in Hermes flows as usual.

The sidecar is the real one (`sidecar.send`, `protocol.Dispatcher`) called in process instead of
over its socket; only MAX is fake (`_fake_max.py`).
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _fake_max import ME, PEER, FakeConnection, FakeMax, user
from _helpers import FakeCtx, load_plugin, plugin_module, sidecar_module

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
hooks = sys.modules[f"{plugin.__name__}.max_messenger.hooks"]
gate = sys.modules[f"{plugin.__name__}.max_messenger.gate"]
drafts_mod = sys.modules[f"{plugin.__name__}.max_messenger.drafts"]
client = sys.modules[f"{plugin.__name__}.max_messenger.client"]
preview = plugin_module("preview")
send = sidecar_module("send")
journal_mod = sidecar_module("journal")
protocol = sidecar_module("protocol")

OWNER = "42"
_TMP = tempfile.TemporaryDirectory()
TEXT = "Привет! *bold* <tag> & `code` https://example.com/x?y=1 \"кавычки\" 😀 sk-SECRETLIKE0123456789"


def tearDownModule():
    _TMP.cleanup()


DM = {"platform": "telegram", "chat_type": "dm", "actor_id": OWNER, "session_key": "s1", "cron": "", "source": ""}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Harness:
    def __init__(self, settings=None, post_ok=True, facts=None, max_=None):
        self.settings = FakeCtx({"send_enabled": True, "gateway_actor_ids": [OWNER], **(settings or {})})
        self.clock = Clock(1000.0)          # the plugin's monotonic clock
        self.wall = Clock(time.time())      # the sidecar's wall clock
        self.drafts = drafts_mod.Drafts(clock=self.clock)
        self.posted = []
        self.post_ok = post_ok
        self.facts = dict(facts or DM)
        self.data_dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        venv_python = self.data_dir / "venv-python"
        venv_python.write_text("", encoding="utf-8")
        (self.data_dir / client.SETUP_FILE).write_text(
            json.dumps({"python": client.current_python(), "venv_python": str(venv_python)}), encoding="utf-8")
        self.max = max_ or FakeMax()
        self.journal_path = self.data_dir / "journal.jsonl"
        self.sender = send.Sender(FakeConnection(self.max), journal_mod.Journal(self.journal_path),
                                  clock=self.wall)
        self.dispatcher = protocol.Dispatcher({"prepare": self.sender.prepare, "send": self.sender.send,
                                               "cancel": self.sender.cancel, "outcome": self.sender.outcome})
        self.calls = []
        self.sidecar_down = False
        self.lost = set()  # operations whose answer never comes back
        self.handlers = tools.make_handlers(lambda: self.data_dir, self.settings.get_config,
                                            drafts=self.drafts, post_message=self._post,
                                            facts=lambda: self.facts, call=self._call)
        self.hooks = hooks.make_hooks(lambda: self.data_dir, self.settings.get_config,
                                      drafts=self.drafts, facts=lambda: self.facts)

    def _call(self, data_dir, op, args, timeout):
        self.calls.append((op, dict(args), timeout))
        if self.sidecar_down:
            return protocol.failure("sidecar_down")
        answer = asyncio.run(self.dispatcher.handle(protocol.request(op, args, timeout=timeout)))
        return protocol.failure("sidecar_timeout") if op in self.lost else answer

    def _post(self, text):
        self.posted.append(text)
        return {"ok": self.post_ok, "delivered": self.post_ok}

    def draft(self, text=TEXT, chat_id=11, **extra):
        return json.loads(self.handlers["max_send_draft"]({"chat_id": chat_id, "text": text, **extra}))

    def hook(self, draft_id):
        return self.hooks["pre_tool_call"](tool_name="max_send_confirm", args={"draft_id": draft_id}, task_id="t")

    def answer(self, draft_id, choice):
        self.hooks["post_approval_response"](pattern_key=f"plugin_rule:max_send:{draft_id}", choice=choice,
                                             tool_call_id="call_1")

    def confirm(self, draft_id):
        return json.loads(self.handlers["max_send_confirm"]({"draft_id": draft_id}))

    def sidecar_states(self):
        """{draft key: [states]} from the sidecar journal."""
        out = {}
        if self.journal_path.exists():
            for line in self.journal_path.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                out.setdefault(rec["key"], []).append(rec["state"])
        return out


def local(source, **extra):
    """A turn of a local session (CLI, TUI, Desktop, ACP...) as the gateway binds it: no messaging
    platform, the session's creation label in its policy."""
    return {"platform": "", "chat_type": "", "actor_id": "", "session_key": "agent:main:local:9",
            "cron": "", "source": source, **extra}


class GateTest(unittest.TestCase):
    """Who may use the max_* tools (plan step 8).

    - Telegram: an allowed person in a direct chat with the bot, in a bound session.
    - Local sessions (CLI, TUI, Desktop, ACP): reading only, and only when the owner turned on
      `allow_local_sessions`; sending never (v1 sends from Telegram only).
    - Cron, kanban and every other automation or unknown surface: never, whatever the settings.
    - Values left in the process environment from an earlier session never count as context.
    - Every refusal comes before the sidecar is asked anything and before anything is posted.
    """

    def test_only_an_allowed_person_in_a_dm_passes(self):
        cfg = FakeCtx({"gateway_actor_ids": [OWNER]}).get_config
        self.assertIsNone(gate.refusal(DM, cfg))
        cases = {
            "no_session_context": None,
            "cron": {**DM, "cron": "1"},
            "surface_not_allowed": {**DM, "platform": "discord"},
            "not_dm": {**DM, "chat_type": "forum"},
            "actor_not_allowed": {**DM, "actor_id": "43"},
            "no_session": {**DM, "session_key": ""},
        }
        for reason, facts in cases.items():
            self.assertEqual(gate.refusal(facts, cfg), reason)
        self.assertEqual(gate.refusal({**DM, "actor_id": ""}, cfg), "actor_not_allowed")
        self.assertEqual(gate.refusal(DM, FakeCtx({}).get_config), "actor_not_allowed")
        self.assertIsNone(gate.refusal(DM, cfg, sending=True), "Telegram may send")

    def test_local_sessions_read_only_when_the_owner_allowed_it(self):
        off = FakeCtx({"gateway_actor_ids": [OWNER]}).get_config
        on = FakeCtx({"gateway_actor_ids": [OWNER], "allow_local_sessions": True}).get_config
        for source in ("cli", "tui", "gui", "acp"):
            self.assertEqual(gate.refusal(local(source), off), "local_not_allowed", source)
            self.assertIsNone(gate.refusal(local(source), on), source)
            for cfg in (off, on):
                self.assertEqual(gate.refusal(local(source), cfg, sending=True), "send_unsupported_surface",
                                 source)

    def test_automation_and_unknown_surfaces_are_refused_whatever_the_settings(self):
        on = FakeCtx({"gateway_actor_ids": [OWNER], "allow_local_sessions": True}).get_config
        self.assertEqual(gate.refusal(local("kanban"), on), "kanban")
        self.assertEqual(gate.refusal(local("kanban"), on, sending=True), "kanban")
        self.assertEqual(gate.refusal(local("cli", cron="1"), on), "cron")
        # `hermes -z`, third-party integrations, cron and rooms run as local sessions too, and a
        # label this build does not know may be anything: only the four interactive clients pass.
        for source in ("oneshot", "tool", "cron", "bot_room", "a2a", "local", "", "TUI", "something-new"):
            self.assertEqual(gate.refusal(local(source), on), "surface_not_allowed", repr(source))
        # A Telegram turn of a person outside the list does not become "local" by carrying a label,
        # and neither does a turn of another messaging platform: a mixed context is refused.
        self.assertEqual(gate.refusal({**DM, "actor_id": "43", "source": "tui"}, on), "actor_not_allowed")
        self.assertEqual(gate.refusal(local("tui", platform="discord"), on), "surface_not_allowed")

    def test_refused_context_gets_nothing_and_nothing_is_posted(self):
        h = Harness(facts={**DM, "chat_type": "group"})
        for name in ("max_me", "max_chats", "max_send_draft"):
            args = {"chat_id": 7, "text": "x"} if name == "max_send_draft" else {}
            self.assertEqual(json.loads(h.handlers[name](args))["status"], "refused", name)
        self.assertEqual(h.posted, [])
        self.assertEqual(h.calls, [])
        self.assertEqual(h.hook("whatever")["action"], "block")

    def test_an_allowed_local_session_reads_but_cannot_draft_or_confirm(self):
        h = Harness(settings={"allow_local_sessions": True}, facts=local("tui"))
        json.loads(h.handlers["max_me"]({}))
        self.assertEqual([c[0] for c in h.calls], ["me"], "reading reaches the sidecar")
        h.calls.clear()
        for name, args in (("max_send_draft", {"chat_id": 7, "text": "x"}), ("max_send_confirm", {"draft_id": "ab"})):
            answer = json.loads(h.handlers[name](args))
            self.assertEqual((answer["status"], answer.get("reason")), ("refused", "send_unsupported_surface"), name)
        verdict = h.hook("ab")
        self.assertEqual(verdict["action"], "block")
        self.assertIn("send_unsupported_surface", verdict["message"])
        self.assertEqual(h.calls, [])
        self.assertEqual(h.posted, [])

    def test_kanban_and_a_local_session_by_default_get_nothing(self):
        for settings, facts in (({"allow_local_sessions": True}, local("kanban")), ({}, local("cli"))):
            h = Harness(settings=settings, facts=facts)
            for name in ("max_me", "max_chats", "max_history", "max_status"):
                self.assertEqual(json.loads(h.handlers[name]({"chat_id": 7}))["status"], "refused", name)
            self.assertEqual(h.calls, [], facts["source"])


class SettingsTest(unittest.TestCase):
    """Settings are written by hand into config.yaml, and Hermes only logs a warning when a value
    does not match `config_schema`, then hands it over as it is. A switch is on only when it is the
    boolean `true`; a mistyped value never widens access and never breaks the gate."""

    def cfg(self, **settings):
        return FakeCtx(settings).get_config

    def test_a_single_id_written_without_a_list_means_that_one_person(self):
        for written in ("4243", 4243, ["4243"], [4243]):
            cfg = self.cfg(gateway_actor_ids=written)
            self.assertIsNone(gate.refusal({**DM, "actor_id": "4243"}, cfg), repr(written))
            for other in ("4", "2", "424", ""):
                self.assertEqual(gate.refusal({**DM, "actor_id": other}, cfg), "actor_not_allowed",
                                 f"{written!r} must not let {other!r} in")

    def test_an_id_list_of_another_shape_lets_nobody_in(self):
        for written in ({"4243": True}, True, 4243.0, [True], [None], [["4243"]], None):
            cfg = self.cfg(gateway_actor_ids=written)
            for actor in ("4243", "1", "True", "None"):
                self.assertEqual(gate.refusal({**DM, "actor_id": actor}, cfg), "actor_not_allowed",
                                 f"{written!r} / {actor!r}")

    def test_a_switch_is_on_only_when_it_is_true(self):
        for written in ("true", "false", "yes", 1, "1", [True], {"x": 1}):
            self.assertEqual(gate.refusal(local("tui"), self.cfg(allow_local_sessions=written)),
                             "local_not_allowed", repr(written))
            h = Harness(settings={"send_enabled": written})
            self.assertEqual(h.draft()["status"], "send_disabled", repr(written))
            self.assertEqual(h.hook("ab")["action"], "block", repr(written))
            self.assertEqual((h.calls, h.posted), ([], []), repr(written))
        self.assertIsNone(gate.refusal(local("tui"), self.cfg(allow_local_sessions=True)))

    def test_turning_sending_off_stops_a_pending_draft_at_the_card(self):
        for written in (False, "true", "false"):
            h = Harness()
            draft_id = h.draft()["draft_id"]
            h.settings.settings["send_enabled"] = written
            self.assertEqual(h.hook(draft_id)["action"], "block", repr(written))
            h.answer(draft_id, "once")
            self.assertEqual(h.confirm(draft_id)["status"], "send_disabled", repr(written))
            self.assertEqual(h.max.sent, [], repr(written))

    def test_only_false_lifts_dm_only(self):
        group = {**DM, "chat_type": "group"}
        for written in ("false", "no", 0, None, "", []):
            cfg = self.cfg(gateway_actor_ids=[OWNER], gateway_dm_only=written)
            self.assertEqual(gate.refusal(group, cfg), "not_dm", repr(written))
        self.assertIsNone(gate.refusal(group, self.cfg(gateway_actor_ids=[OWNER], gateway_dm_only=False)))


class SessionFactsTest(unittest.TestCase):
    """What the gate is told about the turn comes from what Hermes bound for it, never from the
    process environment (a gateway keeps the variables of whatever started it)."""

    STALE = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_TYPE": "dm",
             "HERMES_SESSION_ACTOR_ID": OWNER, "HERMES_SESSION_KEY": "agent:main:telegram:dm:1",
             "HERMES_SESSION_SOURCE": "tui"}

    def hermes(self, bound, policy=None, with_policy_module=True):
        """Stand-ins for the two Hermes modules, with their contract: `bound_session_env` gives ""
        for anything this turn did not bind, `get_session_env` falls back to the process env."""
        context = types.ModuleType("gateway.session_context")
        context.bound_session_env = lambda name: bound.get(name, "")
        context.get_session_env = lambda name, default="": bound.get(name, os.environ.get(name, default))
        modules = {"gateway": types.ModuleType("gateway"), "gateway.session_context": context}
        if with_policy_module:
            policies = types.ModuleType("gateway.session_policy")
            policies.active_policy = lambda: policy
            modules["gateway.session_policy"] = policies
        return mock.patch.dict(sys.modules, modules)

    def test_values_left_in_the_process_environment_are_not_a_context(self):
        cfg = FakeCtx({"gateway_actor_ids": [OWNER], "allow_local_sessions": True}).get_config
        with mock.patch.dict(os.environ, self.STALE), self.hermes({}):
            facts = gate.session_facts()
        self.assertIsNotNone(facts)
        self.assertIsNotNone(gate.refusal(facts, cfg))
        self.assertEqual(facts["platform"], "")
        self.assertEqual(facts["source"], "")

    def test_a_bound_telegram_dm_is_seen_as_one(self):
        cfg = FakeCtx({"gateway_actor_ids": [OWNER]}).get_config
        bound = {k: v for k, v in self.STALE.items() if k != "HERMES_SESSION_SOURCE"}
        with self.hermes(bound):
            self.assertIsNone(gate.refusal(gate.session_facts(), cfg, sending=True))

    def test_the_local_client_comes_from_the_turns_policy(self):
        on = FakeCtx({"allow_local_sessions": True}).get_config
        bound = {"HERMES_SESSION_KEY": "agent:main:local:9"}
        with self.hermes(bound, policy=SimpleNamespace(source="gui", platform="desktop")):
            self.assertIsNone(gate.refusal(gate.session_facts(), on))
        with self.hermes(bound, policy=SimpleNamespace(source="kanban", platform="cli")):
            self.assertEqual(gate.refusal(gate.session_facts(), on), "kanban")
        with self.hermes(bound, policy=None):
            self.assertEqual(gate.refusal(gate.session_facts(), on), "surface_not_allowed")
        with self.hermes(bound, with_policy_module=False):
            self.assertEqual(gate.refusal(gate.session_facts(), on), "surface_not_allowed")

    def test_outside_hermes_there_is_no_context(self):
        with mock.patch.dict(sys.modules, {"gateway": None, "gateway.session_context": None}):
            self.assertIsNone(gate.session_facts())


class ConfirmTest(unittest.TestCase):
    def test_the_preview_shows_where_the_text_goes_and_the_exact_text(self):
        h = Harness()
        result = h.draft(TEXT, reply_to=77)
        self.assertEqual(result["status"], "draft_ready")
        self.assertEqual(len(h.posted), 1)
        shown = h.posted[0]
        self.assertTrue(shown.endswith("\n\n" + TEXT), "the exact text, after the header")
        header = shown[: -len(TEXT)]
        self.assertIn("#" + result["draft_id"][:6], header)
        self.assertIn("Олег Петров", header)
        self.assertIn("11", header)
        self.assertIn("Когда созвонимся?", header, "what the message answers")
        self.assertIn("черновик", header.lower(), "the preview speaks Russian")
        self.assertEqual(h.max.sent, [], "a draft sends nothing")

    def test_the_card_asks_with_a_key_of_this_draft_and_names_the_chat(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        verdict = h.hook(draft_id)
        self.assertEqual(verdict["action"], "approve")
        self.assertEqual(verdict["rule_key"], f"max_send:{draft_id}")
        self.assertIn("#" + draft_id[:6], verdict["message"])
        self.assertIn("Олег Петров", verdict["message"])
        self.assertIn(str(len(TEXT)), verdict["message"])
        self.assertIn("отправить", verdict["message"].lower())
        self.assertLessEqual(len(verdict["message"]), 400)
        self.assertNotEqual(h.draft()["draft_id"], draft_id)

    def test_a_name_chosen_by_the_other_person_cannot_forge_the_preview_or_the_card(self):
        plain = Harness()
        plain.draft("текст")
        normal_lines = plain.posted[0].split("\n\n", 1)[0].count("\n")
        tricky = "Олег\nКому: Мама\r‮теkст​⁦ " + "я" * 300
        h = Harness(max_=FakeMax(users=[user(PEER, tricky), user(ME, "Анна", "Смирнова")]))
        draft_id = h.draft("текст")["draft_id"]
        header = h.posted[0].split("\n\n", 1)[0]
        self.assertEqual(header.count("\n"), normal_lines, "no extra lines in the header")
        for ch in ("\r", "‮", "​", "⁦", " "):
            self.assertNotIn(ch, header, repr(ch))
        card = h.hook(draft_id)["message"]
        for ch in ("\n", "\r", "‮", "​", "⁦", " "):
            self.assertNotIn(ch, card, repr(ch))
        self.assertLessEqual(len(card), 400)

    def test_gate_passing_without_a_human_answer_sends_nothing(self):
        # yolo, approvals.mode: off, a saved rule: Hermes approves before asking anyone,
        # so post_approval_response never fires and the handler runs anyway.
        h = Harness()
        draft_id = h.draft()["draft_id"]
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.max.sent, [])

    def test_one_human_yes_is_one_send_of_the_exact_text(self):
        h = Harness()
        draft_id = h.draft(reply_to="77")["draft_id"]
        h.answer(draft_id, "once")
        result = h.confirm(draft_id)
        self.assertEqual(result["status"], "sent_verified")
        self.assertEqual(h.max.sent, [(11, TEXT, 77)])
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.hook(draft_id)["action"], "block")
        self.assertEqual(len(h.max.sent), 1)

    def test_session_and_always_count_for_this_draft_only(self):
        for choice in ("session", "always"):
            h = Harness()
            first = h.draft()["draft_id"]
            h.answer(first, choice)
            self.assertEqual(h.confirm(first)["status"], "sent_verified", choice)
            second = h.draft()["draft_id"]
            self.assertEqual(h.hook(second)["action"], "approve", choice)
            self.assertEqual(h.confirm(second)["status"], "not_confirmed", choice)
            self.assertEqual(len(h.max.sent), 1, choice)

    def test_no_deny_timeout_or_cancel_sends(self):
        for choice in ("deny", "timeout", "cancelled", "notify_failed", ""):
            h = Harness()
            draft_id = h.draft()["draft_id"]
            h.answer(draft_id, choice)
            self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed", choice)
            self.assertEqual(h.max.sent, [], choice)

    def test_a_yes_to_another_key_does_not_confirm_this_draft(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.hooks["post_approval_response"](pattern_key="plugin_rule:tirith:x", choice="once")
        h.hooks["post_approval_response"](pattern_key="plugin_rule:max_send:" + "0" * 16, choice="once")
        h.hooks["post_approval_response"](pattern_key=draft_id, choice="once")
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.max.sent, [])

    def test_new_draft_cancels_the_old_one(self):
        h = Harness()
        old = h.draft()["draft_id"]
        new = h.draft("second")["draft_id"]
        self.assertEqual(h.hook(old)["action"], "block")
        h.answer(old, "once")
        self.assertEqual(h.confirm(old)["status"], "not_confirmed")
        self.assertEqual(h.hook(new)["action"], "approve")
        self.assertEqual(h.sidecar_states()[old], ["prepared", "superseded"])

    def test_other_session_cannot_use_the_draft(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.facts = {**DM, "session_key": "s2"}
        self.assertEqual(h.hook(draft_id)["action"], "block")
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.max.sent, [])

    def test_expired_draft_cannot_be_confirmed(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.clock.now += drafts_mod.DRAFT_TTL_SECONDS + 1
        h.wall.now += drafts_mod.DRAFT_TTL_SECONDS + 1
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        self.assertEqual(h.hook(draft_id)["action"], "block")
        self.assertEqual(h.max.sent, [])

    def test_failed_preview_leaves_nothing_to_send(self):
        h = Harness(post_ok=False)
        result = h.draft()
        self.assertEqual(result["status"], "preview_failed")
        self.assertNotIn("draft_id", result)
        self.assertEqual(h.drafts._by_id, {})
        self.assertEqual(list(h.sidecar_states().values()), [["prepared", "cancelled"]])

    def test_preview_limit_is_3000_utf16_units_for_the_whole_preview(self):
        h = Harness()
        h.draft("a")
        overhead = preview.utf16_len(h.posted[-1]) - 1
        exact = "😀" * ((3000 - overhead) // 2) + "a" * ((3000 - overhead) % 2)
        self.assertEqual(h.draft(exact)["status"], "draft_ready")
        self.assertEqual(preview.utf16_len(h.posted[-1]), 3000)
        self.assertTrue(h.posted[-1].endswith(exact))
        result = h.draft(exact + "a")
        self.assertEqual(result["status"], "too_long")
        self.assertNotIn("draft_id", result)
        self.assertEqual(len(h.posted), 2, "the 3001 preview is not posted")
        self.assertEqual(sorted(s[-1] for s in h.sidecar_states().values()),
                         ["cancelled", "superseded", "superseded"],
                         "its sidecar draft is cancelled; a new attempt replaces the older drafts")
        self.assertEqual(h.drafts._by_id, {}, "and the plugin keeps none of them either")
        calls = len(h.calls)
        self.assertEqual(h.draft("я" * 3001)["status"], "too_long")
        self.assertEqual(len(h.calls), calls, "a text over the limit alone does not reach the sidecar")

    def test_only_known_arguments_reach_the_sidecar_and_the_session_is_the_bound_one(self):
        h = Harness()
        h.handlers["max_send_draft"]({"chat_id": 11, "text": "x", "session_key": "s2", "foo": 1})
        op, args, timeout = h.calls[0]
        self.assertEqual(op, "prepare")
        self.assertEqual(args, {"session_key": "s1", "chat_id": 11, "text": "x"})
        self.assertLessEqual(timeout, 10)
        for bad in ({"chat_id": 11, "text": "x", "reply_to": "abc"}, {"chat_id": 11, "text": "x", "reply_to": True},
                    {"chat_id": "11", "text": "x"}, {"chat_id": 11, "text": " "}):
            self.assertEqual(json.loads(h.handlers["max_send_draft"](bad))["status"], "invalid_arguments", bad)
        self.assertEqual(len(h.calls), 1)

    def test_a_stopped_sidecar_means_no_draft_and_nothing_posted(self):
        h = Harness()
        h.sidecar_down = True
        self.assertEqual(h.draft()["status"], "sidecar_down")
        self.assertEqual(h.posted, [])
        self.assertEqual(h.drafts._by_id, {})

    def test_a_lost_answer_to_a_send_is_reported_as_unknown_and_not_to_be_repeated(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.lost.add("send")
        result = h.confirm(draft_id)
        self.assertEqual(result["status"], "sidecar_timeout")
        self.assertIn("max_status", result["hint"])
        self.assertIn("not", result["hint"].lower())
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed", "the yes is used up")
        self.assertEqual(len(h.max.sent), 1)

    def test_max_status_reads_the_outcome_of_a_draft(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.answer(draft_id, "once")
        h.confirm(draft_id)
        result = json.loads(h.handlers["max_status"]({"draft_id": draft_id}))
        self.assertEqual(result["draft"]["state"], "sent_verified")
        self.assertEqual(h.calls[-1][0], "outcome")

    def test_sending_off_blocks_everything(self):
        h = Harness(settings={"send_enabled": False})
        self.assertEqual(h.draft()["status"], "send_disabled")
        self.assertEqual(h.confirm("x")["status"], "send_disabled")
        self.assertEqual(h.hook("x")["action"], "block")
        self.assertEqual(h.posted, [])
        self.assertEqual(h.calls, [])

    def test_turning_sending_off_stops_a_draft_made_before(self):
        h = Harness()
        draft_id = h.draft()["draft_id"]
        h.settings.settings["send_enabled"] = False
        self.assertEqual(h.hook(draft_id)["action"], "block")
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "send_disabled")
        self.assertEqual(h.max.sent, [])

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
