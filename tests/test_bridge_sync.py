"""Requirements for the plugin side of the bridge (plan step 9, part one).

What a person relies on:
- the bridge is on only with `bridge.enabled: true` (a real yes, not a string) and a numeric chat;
  anything else means off, also in the dispatch hook;
- the sidecar gets the bridge settings and the bot token from the gateway: the token is read from
  Hermes secrets and goes only to the sidecar socket; a bridge that is off sends no token;
- after a sidecar restart the bridge comes back soon: any gateway message or `max_*` call hands the
  settings over again, at most every ten minutes, and the hourly idle task does it too; handing over
  never holds the message or the tool and never raises.
"""
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers import FakeCtx, load_plugin, on_loop, plugin_module, sidecar_module

bridge = plugin_module("bridge")
hooks_mod = plugin_module("hooks")
drafts_mod = plugin_module("drafts")
links_mod = sidecar_module("links")

TOKEN = "123456:SECRET-BOT-TOKEN"
TG_CHAT, TG_THREAD = -1001234567890, 42


def config(**bridge_over):
    node = {"enabled": True, "chat_id": str(TG_CHAT), "thread_id": str(TG_THREAD),
            "allowed_user_ids": ["100200300"], "group_ids": [12]}
    node.update(bridge_over)
    settings = {"bridge": node}

    def get_config(key, default=None):
        return settings.get(key, default)
    return get_config


class Calls:
    def __init__(self, delay=0.0, answer=None):
        self.made, self.delay = [], delay
        self.answer = answer or {"ok": True, "status": "ok"}

    def __call__(self, data_dir, op, args, timeout):
        self.made.append((op, dict(args), timeout))
        time.sleep(self.delay)
        return self.answer


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_sync(get_config=None, calls=None, secret=TOKEN, clock=None, spawn=None):
    return bridge.Sync(lambda: Path("/nonexistent"), get_config or config(),
                       get_secret=lambda name: secret if name == "TELEGRAM_BOT_TOKEN" else None,
                       call=calls or Calls(), clock=clock or Clock(), spawn=spawn)


class SettingsTest(unittest.TestCase):
    def test_on_only_with_a_real_true_and_a_numeric_chat(self):
        s = bridge.settings(config())
        self.assertEqual((s["enabled"], s["chat_id"], s["thread_id"], s["group_ids"]),
                         (True, TG_CHAT, TG_THREAD, [12]))
        self.assertEqual(s["allowed_user_ids"], {"100200300"})
        for off in ({"enabled": "true"}, {"enabled": "false"}, {"enabled": 1}, {"chat_id": ""},
                    {"chat_id": "мостовой"}, {"chat_id": True}, {"thread_id": "42a"}):
            self.assertFalse(bridge.settings(config(**off))["enabled"], off)
        self.assertFalse(bridge.settings(lambda key, default=None: "yes")["enabled"])
        self.assertIsNone(bridge.settings(config(thread_id=""))["thread_id"])
        self.assertEqual(bridge.settings(config(group_ids="12"))["group_ids"], [12])
        self.assertEqual(bridge.settings(config(group_ids=["12", "x"]))["group_ids"], [12])


class NewSettingsTest(unittest.TestCase):
    """0.4.0: numbers of contacts only with a real true; moderators may hide senders, read as ids."""

    def test_contact_phone_is_on_only_with_a_real_true(self):
        self.assertFalse(bridge.settings(config())["contact_phone"])
        for value in ("true", 1, "yes", None):
            self.assertFalse(bridge.settings(config(contact_phone=value))["contact_phone"], value)
        self.assertTrue(bridge.settings(config(contact_phone=True))["contact_phone"])

    def test_the_sidecar_gets_contact_phone(self):
        calls = Calls()
        make_sync(get_config=config(contact_phone=True), calls=calls).run()
        self.assertIs(calls.made[0][1]["contact_phone"], True)

    def test_moderators_are_ids_and_include_who_may_write_to_max(self):
        s = bridge.settings(config(moderator_ids=["777", 888]))
        self.assertEqual(s["moderator_ids"], {"777", "888", "100200300"})
        self.assertEqual(bridge.settings(config())["moderator_ids"], {"100200300"})
        self.assertEqual(s["allowed_user_ids"], {"100200300"}, "moderators do not get to write to MAX")


class SyncTest(unittest.TestCase):
    def test_the_sidecar_gets_the_settings_and_the_token(self):
        calls = Calls()
        make_sync(calls=calls).run()
        self.assertEqual(len(calls.made), 1)
        op, args, timeout = calls.made[0]
        self.assertEqual(op, "bridge_configure")
        self.assertEqual(args, {"enabled": True, "chat_id": TG_CHAT, "thread_id": TG_THREAD,
                                "group_ids": [12], "contact_phone": False, "token": TOKEN})
        self.assertLessEqual(timeout, 2)

    def test_a_bridge_that_is_off_sends_no_token(self):
        calls = Calls()
        make_sync(get_config=config(enabled=False), calls=calls).run()
        self.assertEqual(calls.made[0][1], {"enabled": False})

    def test_without_a_token_the_sidecar_is_not_asked(self):
        calls = Calls()
        self.assertEqual(make_sync(calls=calls, secret=None).run(), "token_missing")
        self.assertEqual(calls.made, [])

    def test_a_kick_hands_over_at_most_every_ten_minutes_and_never_waits(self):
        calls, clock = Calls(delay=3.0), Clock()
        sync = make_sync(calls=calls, clock=clock)
        started = time.monotonic()
        sync.kick()
        sync.kick()
        self.assertLess(time.monotonic() - started, 0.5)
        clock.t += 599
        sync.kick()
        clock.t += 2
        sync.kick()
        deadline = time.monotonic() + 10
        while len(calls.made) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)
        self.assertEqual(len(calls.made), 2)

    def test_a_forced_kick_hands_over_at_once(self):
        """A sidecar that says it has no bridge settings (it restarted) gets them without the wait."""
        calls, clock = Calls(), Clock()
        spawned = []
        sync = make_sync(calls=calls, clock=clock, spawn=lambda fn: spawned.append(fn) or fn())
        sync.kick()
        clock.t += 5
        sync.kick()
        sync.kick(force=True)
        self.assertEqual(len(calls.made), 2)

    def test_a_kick_never_raises(self):
        def broken(key, default=None):
            raise RuntimeError("config")

        def no_secrets(name):
            raise RuntimeError("secret scope")

        def failing_call(*a):
            raise OSError("socket")

        ran = []

        def spawn(fn):
            ran.append(fn)
            fn()

        bridge.Sync(lambda: Path("/x"), broken, get_secret=lambda n: TOKEN, call=Calls(), spawn=spawn).kick()
        bridge.Sync(lambda: Path("/x"), config(), get_secret=no_secrets, call=Calls(), spawn=spawn).kick()
        bridge.Sync(lambda: Path("/x"), config(), get_secret=lambda n: TOKEN, call=failing_call,
                    spawn=spawn).kick()


class SyncLogTest(unittest.TestCase):
    def test_a_failing_hand_over_logs_the_error_type_only(self):
        def leaky_call(*a):
            raise OSError(f"socket failed while sending {TOKEN}")

        def leaky_config(key, default=None):
            raise RuntimeError(f"config has {TOKEN}")

        with self.assertLogs("max_messenger.bridge", level="WARNING") as logs:
            make_sync(calls=leaky_call).run()
            make_sync(get_config=leaky_config).run()
            make_sync(calls=leaky_call, spawn=lambda fn: fn()).kick()
        self.assertEqual(len(logs.output), 3)
        for line in logs.output:
            self.assertNotIn("SECRET-BOT-TOKEN", line)


class DispatchHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        # 7001 is a known bridge post
        links = links_mod.Links(self.data_dir / "bridge.db")
        links.mark(11, 77, 1_700_000_000_000, tg_chat_id=TG_CHAT, tg_message_id=7001)
        links.close()

    def tearDown(self):
        self.tmp.cleanup()

    def taken(self, data_dir, op, args, timeout):
        self.handed_over.append(op)
        return {"ok": True, "status": "accepted"}

    def make_hook(self, get_config, sync=None):
        self.handed_over = getattr(self, "handed_over", [])
        return on_loop(hooks_mod.make_hooks(lambda: self.data_dir, get_config, drafts=drafts_mod.Drafts(),
                                            sync=sync, call=self.taken,
                                            notify=lambda *a: None)["pre_gateway_dispatch"])

    @staticmethod
    def event(chat_id=TG_CHAT, thread_id=TG_THREAD, reply_to="7001", user_id="100200300"):
        source = types.SimpleNamespace(chat_id=str(chat_id), thread_id=str(thread_id), user_id=user_id)
        return types.SimpleNamespace(source=source, reply_to_message_id=reply_to, text="ответ",
                                     message_id="7100", media_urls=[])

    def test_a_bridge_switched_off_with_a_string_hands_nothing_over(self):
        self.assertEqual(self.make_hook(config())(event=self.event())["action"], "skip")  # on: taken
        self.assertEqual(self.handed_over, ["bridge_reply"])
        self.handed_over.clear()
        off = self.make_hook(config(enabled="false"))
        self.assertEqual(off(event=self.event())["action"], "skip", "the post quotes MAX: not for the model")
        self.assertIsNone(off(event=self.event(reply_to="7999")), "a message the bridge did not post")
        self.assertEqual(self.handed_over, [])
        self.assertIsNone(self.make_hook(config(thread_id=str(TG_THREAD + 1)))(event=self.event()))

    def test_any_message_kicks_a_hand_over_and_the_hook_still_answers_at_once(self):
        kicked = []
        sync = types.SimpleNamespace(kick=lambda: kicked.append(1) or time.sleep(0))
        hook = self.make_hook(config(), sync=sync)
        self.assertIsNone(hook(event=self.event(chat_id=-100555, reply_to=None)))
        self.assertEqual(kicked, [1])

    def test_a_kick_that_raises_does_not_change_what_the_hook_answers(self):
        def boom():
            raise RuntimeError("sync")
        hook = self.make_hook(config(), sync=types.SimpleNamespace(kick=boom))
        self.assertIsNone(hook(event=self.event(chat_id=-100555, reply_to=None)))


class ToolKickTest(unittest.TestCase):
    def test_a_max_tool_call_kicks_a_hand_over(self):
        tools_mod = plugin_module("tools")
        kicked = []
        handlers = tools_mod.make_handlers(
            lambda: Path("/nonexistent"), lambda key, default=None: default, drafts=drafts_mod.Drafts(),
            post_message=lambda text: None, sync=types.SimpleNamespace(kick=lambda: kicked.append(1)),
            facts=lambda: {"platform": "telegram", "chat_type": "dm", "actor_id": "1", "session_key": "s",
                           "cron": "", "source": ""},
            call=lambda *a: {"status": "ok"})
        handlers["max_status"]({})
        self.assertEqual(kicked, [], "a refused call asks nothing")  # nobody is allowed by default
        allowed = {"gateway_actor_ids": ["1"]}
        handlers = tools_mod.make_handlers(
            lambda: Path("/nonexistent"), lambda key, default=None: allowed.get(key, default),
            drafts=drafts_mod.Drafts(), post_message=lambda text: None,
            sync=types.SimpleNamespace(kick=lambda: kicked.append(1)),
            facts=lambda: {"platform": "telegram", "chat_type": "dm", "actor_id": "1", "session_key": "s",
                           "cron": "", "source": ""},
            call=lambda *a: {"status": "ok"})
        handlers["max_status"]({})
        self.assertEqual(kicked, [1])


class RegisterTest(unittest.TestCase):
    def test_an_hourly_idle_task_hands_the_settings_over_from_the_start(self):
        ctx = FakeCtx()
        load_plugin().register(ctx)
        task = ctx.idle_tasks["bridge-sync"]
        self.assertEqual((task["interval_hours"], task["min_idle_hours"], task["first_run"]),
                         (1, 0, "immediate"))
        made = []
        plugin_bridge = sys.modules[f"{load_plugin().__name__}.max_messenger.bridge"]
        with mock.patch.object(plugin_bridge.Sync, "_send", lambda self, args: made.append(args) or "ok"):
            self.assertEqual(task["fn"](types.SimpleNamespace(name="bridge-sync")), "ok")
        self.assertEqual(made, [{"enabled": False}])


if __name__ == "__main__":
    unittest.main()
