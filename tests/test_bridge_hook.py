"""Requirements for the bridge hook in the gateway (plan step 9, part two: replies).

What a person relies on:
- in the bridge topic, a reply to a bridge post by a person in `bridge.allowed_user_ids` goes to
  the sidecar (Telegram ids, the text as typed, whether it has media) and never reaches the model;
- a reply to a bridge post by anyone else never reaches the model either (Hermes would hand it the
  MAX text as reply context), and nothing goes to MAX;
- everything else flows as usual: another chat or topic, no reply, a reply to a message that is not
  a bridge post (or one forgotten after 90 days), the bridge switched off;
- a sidecar that is down, hung or not yet given the bridge settings: the reply still stays away
  from the model, the person gets ❌ in the topic, and a sidecar without settings gets them again;
  the hook gives up on the sidecar within 2 s, the rest of the gateway goes on;
- a bridge database the hook cannot read keeps replies in the topic away from the model.

The bridge posts are rows of a real `bridge.db` (`sidecar.links`); the sidecar is a fake `call`.
"""
import socket
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, plugin_module, sidecar_module

hooks_mod = plugin_module("hooks")
drafts_mod = plugin_module("drafts")
notice_mod = plugin_module("notice")
client_mod = plugin_module("client")
links_mod = sidecar_module("links")

TG_CHAT, TG_THREAD = -1001234567890, 42
OWNER, MEMBER = "100200300", "555"
POST, OLD_POST, OTHER_MESSAGE, REPLY = 7001, 6001, 7002, 7100


def config(**bridge_over):
    node = {"enabled": True, "chat_id": str(TG_CHAT), "thread_id": str(TG_THREAD),
            "allowed_user_ids": [OWNER], "group_ids": []}
    node.update(bridge_over)
    return lambda key, default=None: {"bridge": node}.get(key, default)


def event(*, chat_id=TG_CHAT, thread_id=TG_THREAD, user_id=OWNER, reply_to=str(POST), text="Созвонимся в 18:00",
          media_urls=(), message_type="text"):
    source = types.SimpleNamespace(chat_id=str(chat_id), thread_id=None if thread_id is None else str(thread_id),
                                   user_id=user_id)
    return types.SimpleNamespace(source=source, reply_to_message_id=reply_to, text=text, message_id=str(REPLY),
                                 media_urls=list(media_urls), message_type=types.SimpleNamespace(value=message_type),
                                 reply_to_is_own_message=True, reply_to_text="Когда созвонимся?")


class Calls:
    def __init__(self, answer=None):
        self.made = []
        self.answer = answer or {"ok": True, "status": "accepted"}

    def __call__(self, data_dir, op, args, timeout):
        self.made.append((op, dict(args), timeout))
        return self.answer


class HookCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        now = time.time()
        old = links_mod.Links(self.data_dir / "bridge.db", clock=lambda: now - 91 * 24 * 3600)
        old.mark(11, 76, 1_700_000_000_000, tg_chat_id=TG_CHAT, tg_message_id=OLD_POST)
        old.close()
        links = links_mod.Links(self.data_dir / "bridge.db")
        links.mark(11, 77, 1_700_000_000_001, tg_chat_id=TG_CHAT, tg_message_id=POST)
        links.close()
        self.calls = Calls()
        self.notices = []
        self.kicks = []

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, get_config=None, call=None):
        sync = types.SimpleNamespace(kick=lambda force=False: self.kicks.append(force))
        return hooks_mod.make_hooks(
            lambda: self.data_dir, get_config or config(), drafts=drafts_mod.Drafts(), sync=sync,
            call=call or self.calls,
            notify=lambda bridge, reply_to, text: self.notices.append((bridge["chat_id"], reply_to, text)),
        )["pre_gateway_dispatch"]


class ReplyHookTest(HookCase):
    def test_a_reply_of_an_allowed_person_goes_to_the_sidecar_and_not_to_the_model(self):
        self.assertEqual(self.hook()(event=event())["action"], "skip")
        self.assertEqual(len(self.calls.made), 1)
        op, args, timeout = self.calls.made[0]
        self.assertEqual(op, "bridge_reply")
        self.assertEqual(args, {"tg_chat_id": TG_CHAT, "tg_message_id": REPLY, "reply_to": POST,
                                "text": "Созвонимся в 18:00", "media": False})
        self.assertLessEqual(timeout, 2)
        self.assertEqual(self.notices, [])

    def test_a_reply_of_anyone_else_is_kept_from_the_model_and_goes_nowhere(self):
        self.assertEqual(self.hook()(event=event(user_id=MEMBER))["action"], "skip")
        self.assertEqual(self.hook()(event=event(user_id=None))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(self.notices, [])

    def test_media_is_marked_for_the_sidecar(self):
        for e in (event(media_urls=["/tmp/photo.jpg"], text="подпись"), event(message_type="voice", text="")):
            self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual([args["media"] for _, args, _ in self.calls.made], [True, True])

    def test_everything_else_flows_as_usual(self):
        hook = self.hook()
        for e in (event(chat_id=-100555), event(thread_id=TG_THREAD + 1), event(thread_id=None),
                  event(reply_to=None), event(reply_to=str(OTHER_MESSAGE)), event(reply_to=str(OLD_POST)),
                  event(reply_to="not-a-number"), types.SimpleNamespace()):
            self.assertIsNone(hook(event=e))
        self.assertIsNone(self.hook(config(enabled=False))(event=event()))
        self.assertEqual(self.calls.made, [])

    def test_no_bridge_database_yet_means_no_bridge_post(self):
        (self.data_dir / "bridge.db").unlink()
        self.assertIsNone(self.hook()(event=event()))
        self.assertFalse((self.data_dir / "bridge.db").exists(), "the hook does not create the database")

    def test_an_unreadable_bridge_database_keeps_replies_in_the_topic_from_the_model(self):
        (self.data_dir / "bridge.db").write_bytes(b"not a database at all" * 100)
        for name in ("bridge.db-wal", "bridge.db-shm"):
            (self.data_dir / name).unlink(missing_ok=True)
        self.assertEqual(self.hook()(event=event())["action"], "skip")
        self.assertIsNone(self.hook()(event=event(reply_to=None)))
        self.assertEqual(self.calls.made, [])


class SidecarTroubleTest(HookCase):
    def test_a_sidecar_that_is_down_still_keeps_the_reply_from_the_model_and_says_not_sent(self):
        for status in ("sidecar_down", "sidecar_timeout", "error"):
            self.notices.clear()
            hook = self.hook(call=Calls({"ok": False, "status": status}))
            self.assertEqual(hook(event=event())["action"], "skip", status)
            self.assertEqual(len(self.notices), 1, status)
            chat_id, reply_to, text = self.notices[0]
            self.assertEqual((chat_id, reply_to), (TG_CHAT, REPLY))
            self.assertIn("❌", text)

    def test_a_sidecar_without_the_settings_gets_them_again(self):
        hook = self.hook(call=Calls({"ok": False, "status": "bridge_not_ready"}))
        self.assertEqual(hook(event=event())["action"], "skip")
        self.assertIn(True, self.kicks)
        self.assertIn("❌", self.notices[0][2])

    def test_answers_the_sidecar_gives_itself_need_no_word_from_the_hook(self):
        for status in ("accepted", "duplicate", "refused", "not_a_bridge_message"):
            hook = self.hook(call=Calls({"ok": True, "status": status}))
            self.assertEqual(hook(event=event())["action"], "skip", status)
        self.assertEqual(self.notices, [])

    @unittest.skipUnless(POSIX, "unix sockets")
    def test_a_hung_sidecar_holds_the_reply_2_s_at_most(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            data_dir = Path(tmp)
            (self.data_dir / "bridge.db").replace(data_dir / "bridge.db")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(data_dir / client_mod.SOCKET_NAME))
            server.listen(4)
            try:
                self.data_dir = data_dir
                hook = self.hook(call=client_mod.call)
                started = time.monotonic()
                answer = hook(event=event())
                spent = time.monotonic() - started
            finally:
                server.close()
        self.assertEqual(answer["action"], "skip")
        self.assertLess(spent, 2.5)
        self.assertIn("❌", self.notices[0][2])


class NoticeTest(unittest.TestCase):
    """The hook's own ❌ when the sidecar cannot answer: one Bot API call, in a thread, never raising."""

    def test_a_notice_is_a_plain_reply_in_the_topic(self):
        sent = []
        notifier = notice_mod.Notifier(lambda name: "1:T" if name == "TELEGRAM_BOT_TOKEN" else None,
                                       post=lambda token, body: sent.append((token, body)),
                                       spawn=lambda fn: fn())
        notifier({"chat_id": TG_CHAT, "thread_id": TG_THREAD}, REPLY, "❌ не отправлено")
        self.assertEqual(sent, [("1:T", {"chat_id": TG_CHAT, "text": "❌ не отправлено",
                                         "link_preview_options": {"is_disabled": True},
                                         "message_thread_id": TG_THREAD,
                                         "reply_parameters": {"message_id": REPLY,
                                                              "allow_sending_without_reply": True}})])

    def test_a_failing_notice_in_its_thread_logs_the_error_type_only(self):
        def broken(token, body):
            raise OSError(f"https://api.telegram.org/bot{token}/sendMessage refused")

        def in_a_thread(fn):
            thread = threading.Thread(target=fn)
            thread.start()
            thread.join()
        escaped = []
        with mock.patch.object(threading, "excepthook", escaped.append), \
                self.assertLogs("max_messenger.notice") as logs:
            notice_mod.Notifier(lambda name: "1:SECRET-BOT-TOKEN", post=broken, spawn=in_a_thread)(
                {"chat_id": TG_CHAT, "thread_id": TG_THREAD}, REPLY, "❌")
        self.assertEqual(escaped, [])
        written = "\n".join(logs.output)
        self.assertIn("OSError", written)
        self.assertNotIn("SECRET-BOT-TOKEN", written)

    def test_a_notice_never_raises(self):
        def broken(token, body):
            raise OSError("network")
        notice_mod.Notifier(lambda name: "1:T", post=broken, spawn=lambda fn: fn())({"chat_id": 1, "thread_id": None},
                                                                                  2, "x")
        notice_mod.Notifier(lambda name: None, post=broken, spawn=lambda fn: fn())({"chat_id": 1, "thread_id": None},
                                                                                 2, "x")


if __name__ == "__main__":
    unittest.main()
