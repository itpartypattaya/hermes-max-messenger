"""Requirements for the bridge hook in the gateway (plan step 9, part two: replies).

What a person relies on:
- in the bridge topic, a reply to a bridge post by a person in `bridge.allowed_user_ids` goes to
  the sidecar (Telegram ids, the text as typed, whether it has media) and never reaches the model;
- a reply to a bridge post by anyone else never reaches the model either (Hermes would hand it the
  MAX text as reply context), and nothing goes to MAX;
- everything else flows as usual: another chat or topic, no reply, a reply to a message that is not
  a bridge post (or one forgotten after 90 days);
- with the bridge switched off its posts are still in the topic: a reply to one never reaches the model
  either, and the person hears that nothing went to MAX;
- a sidecar that is down, hung or not yet given the bridge settings: the reply still stays away
  from the model, the person gets ❌ in the topic (⚠️ "unknown" when the sidecar may have taken it),
  and a sidecar without settings gets them again;
  the hook gives up on the sidecar within 2 s, the rest of the gateway goes on;
- a bridge database the hook cannot read keeps replies in the topic away from the model.

The bridge posts are rows of a real `bridge.db` (`sidecar.links`); the sidecar is a fake `call`.
"""
import re
import socket
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, on_loop, plugin_module, sidecar_module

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
        return on_loop(hooks_mod.make_hooks(
            lambda: self.data_dir, get_config or config(), drafts=drafts_mod.Drafts(), sync=sync,
            call=call or self.calls,
            notify=lambda bridge, reply_to, text: self.notices.append((bridge["chat_id"], reply_to, text)),
        )["pre_gateway_dispatch"])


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
        self.assertEqual(self.calls.made, [])

    def test_with_the_bridge_switched_off_a_reply_to_its_post_is_kept_from_the_model(self):
        hook = self.hook(config(enabled=False))
        for text in ("Созвонимся в 18:00", "!скрыть"):
            self.notices.clear()
            self.assertEqual(hook(event=event(text=text))["action"], "skip", text)
            self.assertEqual([(r, "выключен" in t) for _, r, t in self.notices], [(REPLY, True)], text)
        self.notices.clear()
        self.assertEqual(hook(event=event(user_id=MEMBER))["action"], "skip")
        self.assertIsNone(hook(event=event(reply_to=str(OTHER_MESSAGE))))
        self.assertIsNone(hook(event=event(reply_to=None)))
        self.assertIsNone(self.hook(config(enabled=False, chat_id=""))(event=event()))
        self.assertEqual((self.calls.made, self.notices), ([], []))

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
        for status in ("sidecar_down", "sidecar_incompatible", "error"):
            self.notices.clear()
            hook = self.hook(call=Calls({"ok": False, "status": status}))
            self.assertEqual(hook(event=event())["action"], "skip", status)
            self.assertEqual(len(self.notices), 1, status)
            chat_id, reply_to, text = self.notices[0]
            self.assertEqual((chat_id, reply_to), (TG_CHAT, REPLY))
            self.assertIn("❌", text)

    def test_a_lost_answer_says_the_outcome_is_unknown_not_that_nothing_went(self):
        # the sidecar may have taken the reply: "not sent, reply again" would send it twice
        for status in ("sidecar_timeout", "sidecar_lost"):
            self.notices.clear()
            hook = self.hook(call=Calls({"ok": False, "status": status}))
            self.assertEqual(hook(event=event())["action"], "skip", status)
            self.assertIn("неизвест", self.notices[0][2])
            self.assertNotIn("Не отправлено", self.notices[0][2])

    def test_what_does_not_pass_by_itself_comes_with_the_command_that_mends_it(self):
        for status, commands in (("sidecar_down", ["start"]), ("sidecar_incompatible", ["stop", "start"])):
            for text in ("Созвонимся в 18:00", "!скрыть"):
                self.notices.clear()
                self.hook(call=Calls({"ok": False, "status": status}))(event=event(text=text))
                said = self.notices[0][2]
                self.assertEqual(re.findall(r"hermes max-messenger (\w+)", said), commands)
                self.assertNotIn("позже", said)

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
        self.assertIn("неизвест", self.notices[0][2])


BOT_POST = 7050       # an answer of the bot in the topic (no MAX message behind it)
MODERATOR = "777"     # may hide and show senders, may not write to MAX


class CommandCase(HookCase):
    def setUp(self):
        super().setUp()
        links = links_mod.Links(self.data_dir / "bridge.db")
        links.post(TG_CHAT, BOT_POST, sender_id=2002)
        links.close()
        self.calls = Calls({"ok": True, "status": "done"})


class CommandHookTest(CommandCase):
    """`!скрыть`, `!блок`, `!вернуть` as a reply in the topic: a command, never a message to MAX."""

    def test_a_command_goes_to_the_sidecar_as_a_command_and_never_to_max(self):
        for text, command, block in (("!скрыть", "hide", False), ("!блок", "hide", True),
                                     ("!вернуть", "unhide", False), ("  !Скрыть ", "hide", False)):
            self.calls.made.clear()
            self.assertEqual(self.hook()(event=event(text=text))["action"], "skip", text)
            self.assertEqual(len(self.calls.made), 1, text)
            op, args, timeout = self.calls.made[0]
            self.assertEqual((op, args), ("bridge_command", {
                "tg_chat_id": TG_CHAT, "tg_message_id": REPLY, "reply_to": POST, "command": command,
                "block": block}), text)
            self.assertLessEqual(timeout, 2)
        self.assertEqual(self.notices, [])

    def test_a_mistyped_command_goes_nowhere_and_gets_a_hint(self):
        for text in ("!скрыт", "! скрыть", "!скрыть его", "!", "!block", "!!скрыть"):
            self.notices.clear()
            self.assertEqual(self.hook()(event=event(text=text))["action"], "skip", text)
            self.assertEqual(self.calls.made, [], text)
            self.assertEqual(len(self.notices), 1, text)
            self.assertIn("!скрыть", self.notices[0][2])
            self.assertIn("!вернуть", self.notices[0][2])

    def test_a_command_with_media_still_never_goes_to_max(self):
        self.hook()(event=event(text="!скрыть", media_urls=["/tmp/a.jpg"]))
        self.hook()(event=event(text="!что", message_type="photo"))
        self.assertEqual([op for op, _, _ in self.calls.made], ["bridge_command"])

    def test_moderators_may_command_but_may_not_write_to_max(self):
        hook = self.hook(config(moderator_ids=[MODERATOR]))
        self.assertEqual(hook(event=event(user_id=MODERATOR, text="!скрыть"))["action"], "skip")
        self.assertEqual(hook(event=event(user_id=MODERATOR, text="привет"))["action"], "skip")
        self.assertEqual([op for op, _, _ in self.calls.made], ["bridge_command"])

    def test_people_who_may_write_to_max_may_command_too(self):
        self.hook(config(moderator_ids=[]))(event=event(user_id=OWNER, text="!скрыть"))
        self.assertEqual([op for op, _, _ in self.calls.made], ["bridge_command"])

    def test_anyone_else_cannot_command_and_hears_nothing(self):
        for user in (MEMBER, None):
            self.assertEqual(self.hook()(event=event(user_id=user, text="!скрыть"))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(self.notices, [])

    def test_a_command_on_a_bot_post_goes_to_the_sidecar(self):
        self.hook()(event=event(reply_to=str(BOT_POST), text="!вернуть"))
        self.assertEqual(self.calls.made[0][1]["reply_to"], BOT_POST)

    def test_when_the_sidecar_cannot_take_a_command_the_person_is_told(self):
        for status in ("sidecar_down", "sidecar_timeout", "error", "bridge_not_ready"):
            self.notices.clear()
            hook = self.hook(call=Calls({"ok": False, "status": status}))
            self.assertEqual(hook(event=event(text="!скрыть"))["action"], "skip", status)
            self.assertEqual(len(self.notices), 1, status)
            self.assertIn("❌", self.notices[0][2])
        self.assertIn(True, self.kicks)

    def test_answers_the_sidecar_gives_itself_need_no_word_from_the_hook(self):
        for status in ("done", "duplicate", "unknown_sender", "not_a_bridge_message"):
            self.hook(call=Calls({"ok": True, "status": status}))(event=event(text="!скрыть"))
        self.assertEqual(self.notices, [])


class BotPostHookTest(CommandCase):
    def test_a_reply_to_a_bot_post_reaches_neither_the_model_nor_max(self):
        self.assertEqual(self.hook()(event=event(reply_to=str(BOT_POST), text="спасибо"))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("MAX", self.notices[0][2])
        self.notices.clear()
        self.assertEqual(self.hook()(event=event(user_id=MEMBER, reply_to=str(BOT_POST)))["action"], "skip")
        self.assertEqual(self.notices, [])

    def test_a_bridge_db_of_0_3_0_still_takes_replies(self):
        import sqlite3
        (self.data_dir / "bridge.db").unlink()
        for name in ("bridge.db-wal", "bridge.db-shm"):
            (self.data_dir / name).unlink(missing_ok=True)
        db = sqlite3.connect(str(self.data_dir / "bridge.db"))
        db.execute("CREATE TABLE seen (max_chat_id INTEGER NOT NULL, max_message_id INTEGER NOT NULL, "
                   "time_ms INTEGER NOT NULL, tg_chat_id INTEGER, tg_message_id INTEGER, created REAL NOT NULL, "
                   "PRIMARY KEY (max_chat_id, max_message_id))")
        db.execute("INSERT INTO seen VALUES (11, 77, 1, ?, ?, ?)", (TG_CHAT, POST, time.time()))
        db.commit()
        db.close()
        self.calls = Calls()
        self.assertEqual(self.hook()(event=event())["action"], "skip")
        self.assertEqual([op for op, _, _ in self.calls.made], ["bridge_reply"])
        self.assertIsNone(self.hook()(event=event(reply_to=str(BOT_POST))))


def telegram_reply(text, *, typed=None, own=None, **own_media):
    """An event as the Telegram adapter of Hermes 0.23.4 builds it: `raw_message` is the person's own
    message; a reply to a post with media gets that media cached into `media_urls`, the event retyped
    and a note added to its text (the typed text kept in `_telegram_typed_text`); text messages sent
    within 1.5 s are glued into one event whose `raw_message` is the first of them."""
    e = event(text=text, media_urls=["/home/x/.hermes/cache/audio/a.ogg"] if "Replied-to" in text else [],
              message_type="audio" if "Replied-to" in text else "text")
    raw = {k: None for k in ("voice", "audio", "video", "document", "sticker", "video_note",
                             "animation", "contact", "location", "poll")}
    raw["photo"] = ()  # python-telegram-bot: a message without a photo has an empty tuple, not None
    raw.update(own_media)
    e.raw_message = types.SimpleNamespace(text=own, caption=None, **raw)
    if typed is not None:
        e._telegram_typed_text = typed
    return e


class AdapterShapeTest(HookCase):
    """0.4.1: what the hook sends is the person's own reply, not what the adapter made of it."""

    NOTE = "\n[Replied-to audio 'voice.ogg' saved at: /home/x/.hermes/cache/audio/a.ogg]"

    def test_a_text_reply_to_a_voice_post_goes_to_max_as_that_text(self):
        e = telegram_reply("Перезвоню вечером" + self.NOTE, typed="Перезвоню вечером", own="Перезвоню вечером")
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(len(self.calls.made), 1)
        args = self.calls.made[0][1]
        self.assertEqual((args["text"], args["media"]), ("Перезвоню вечером", False))

    def test_a_text_reply_without_a_photo_is_not_media(self):
        e = telegram_reply("Перезвоню вечером", own="Перезвоню вечером")
        self.assertEqual(e.raw_message.photo, (), "as python-telegram-bot gives a message without a photo")
        self.hook()(event=e)
        args = self.calls.made[0][1]
        self.assertEqual((args["text"], args["media"]), ("Перезвоню вечером", False))

    def test_the_reply_s_own_media_still_counts_as_media(self):
        e = telegram_reply("подпись", own=None, voice=object())
        e.raw_message.caption = "подпись"
        self.hook()(event=e)
        self.assertIs(self.calls.made[0][1]["media"], True)

    def test_a_reply_with_a_link_behind_a_word_goes_with_the_address(self):
        own = "👍 Подробности на сайте"
        link = types.SimpleNamespace(type="text_link", offset=18, length=5, url="https://example.org/x")
        e = telegram_reply("👍 Подробности на сайте (https://example.org/x)", own=own)
        e.raw_message.entities = [types.SimpleNamespace(type="bold", offset=0, length=2, url=None), link]
        self.hook()(event=e)
        self.assertEqual([a["text"] for _, a, _ in self.calls.made], ["👍 Подробности на сайте (https://example.org/x)"])
        self.assertEqual(self.notices, [])

    def test_two_replies_glued_together_send_nothing_and_say_so(self):
        e = telegram_reply("Да, жду\nНет, не смогу", own="Да, жду")
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("❌", self.notices[0][2])
        self.assertIn("по одному", self.notices[0][2])

    def test_a_command_glued_to_a_reply_sends_nothing(self):
        e = telegram_reply("Да, жду\n!скрыть", own="Да, жду")
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)

    def test_a_line_starting_with_a_bang_anywhere_is_never_sent(self):
        e = telegram_reply("Привет\n!скрыть", own="Привет\n!скрыть")
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])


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
