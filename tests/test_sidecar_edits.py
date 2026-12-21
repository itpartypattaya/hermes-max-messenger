"""Requirements for edits and deletions from MAX (0.10.0), in the topic of the direct chat with the bot.

What a person relies on:
- the other person fixed a sum or a phone number in MAX: the post in the topic shows the new text, with
  "✏️ изменено в MAX" right under the line saying who wrote; a photo or a file keeps its file and gets
  the new caption; a voice message is not touched (its caption holds the summary, which is not kept);
- a message still waiting for its turn goes out with the new text, once; one being posted right then
  is corrected right after it is posted;
- the other person deleted a message in MAX: a post younger than 48 hours is deleted from the topic;
  an older one (or one Telegram does not let the bot delete) loses its text and says
  "🗑 Удалено в MAX", without the name; a message still waiting is never posted; one being posted right
  then is deleted right after it is posted; after a gap the catch-up does not post a deleted message;
- once deleted or marked, a later edit does not bring the text back, and a reply to the post no longer
  goes to MAX as a reply to that message;
- a sender hidden with «!скрыть» gets no edits, but a deletion still goes through (privacy);
- what the bridge never posted (a summary, an unknown message, her own messages) changes nothing, and a
  deletion of such a message writes nothing into the bridge's memory;
- Telegram's 429 is waited out once when short; nothing in the log holds the text.
"""
import asyncio
import io
import logging
import sqlite3
import unittest

from _helpers import sidecar_module
from test_sidecar_bridge import PEER, T0, ms, msg
from test_sidecar_dm import DM, TG_DM
from test_sidecar_media_forward import (NEW_DM, OTHER_PERSON, MediaCase, MediaTelegram, new_dialog, photo,
                                        with_attaches)
from test_sidecar_voice import voice

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
contract = sidecar_module("contract")

EDITED = "✏️ изменено в MAX"
DELETED = "🗑 Удалено в MAX"
HOUR = 3600


class EditingTelegram(MediaTelegram):
    """Telegram that also edits and deletes the bot's posts (kept in `wire.posts`)."""

    def _find(self, message_id):
        return next((p for p in self.wire.posts if p["message_id"] == message_id and not p.get("deleted")), None)

    def _fail(self):
        errors = self.wire.change_errors
        if errors:
            raise errors.pop(0)

    async def edit_text(self, chat_id, message_id, text):
        await asyncio.sleep(0)
        self.wire.changes.append(("text", message_id))
        self._fail()
        post = self._find(message_id)
        if post is None or "photo" in post or "document" in post or "voice" in post:
            raise contract.TelegramError(400)
        post["text"] = text

    async def edit_caption(self, chat_id, message_id, caption):
        await asyncio.sleep(0)
        self.wire.changes.append(("caption", message_id))
        self._fail()
        post = self._find(message_id)
        if post is None or not ("photo" in post or "document" in post or "voice" in post):
            raise contract.TelegramError(400)
        post["text"] = caption

    async def delete_messages(self, chat_id, message_ids):
        await asyncio.sleep(0)
        self.wire.changes.append(("delete", tuple(message_ids)))
        if self.wire.delete_errors:
            raise self.wire.delete_errors.pop(0)
        for message_id in message_ids:
            post = self._find(message_id)
            if post is not None:
                post["deleted"] = True


class EditCase(MediaCase):
    def setUp(self):
        super().setUp()
        self.wire.changes = []
        self.wire.change_errors = []
        self.wire.delete_errors = []
        self.log = io.StringIO()
        handler = logging.StreamHandler(self.log)
        logger = logging.getLogger("max_messenger.sidecar")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.configure()

    def make_bridge(self):
        bridge = super().make_bridge()
        bridge._factory = lambda token: EditingTelegram(token, self.wire, self.clock)
        return bridge

    async def _change(self, event):
        self.bridge.on_change(event)

    def change(self, event):
        self.go(self._change(event))
        self.go(self.bridge.idle())

    def edit(self, m, text):
        self.change({"kind": "edit", "message": {**m, "text": text, "status": "EDITED"}})

    def delete(self, *ids, chat_id=DM):
        self.change({"kind": "delete", "chat_id": chat_id, "message_ids": list(ids), "ttl": False})

    def post_of(self, message_id, chat_id=DM):
        return next(p for p in self.wire.posts
                    if self.bridge.links.lookup(TG_DM, p["message_id"]) == {"max_chat_id": chat_id,
                                                                            "max_message_id": message_id})

    def by_id(self, tg_id):
        return next(p for p in self.wire.posts if p["message_id"] == tg_id)

    def shown(self):
        return [p for p in self.wire.posts if not p.get("deleted")]


class EditTest(EditCase):
    def test_an_edited_text_shows_the_new_text_under_the_head_with_a_mark(self):
        m = msg(1, DM, PEER, "Сумма 1000 ₽", t=T0 + 1)
        self.incoming(m)
        post = self.post_of(1)
        posts = len(self.wire.posts)
        self.edit(m, "Сумма 1500 ₽")
        self.assertEqual(len(self.wire.posts), posts)  # the same post, nothing new
        self.assertEqual(self.wire.changes, [("text", post["message_id"])])
        lines = post["text"].split("\n")
        self.assertEqual(lines[1], EDITED)
        self.assertIn("Олег Петров", lines[0])
        self.assertIn("Сумма 1500 ₽", post["text"])
        self.assertNotIn("1000", post["text"])

    def test_the_mark_stays_when_the_new_text_is_cut(self):
        m = msg(1, DM, PEER, "коротко", t=T0 + 1)
        self.incoming(m)
        self.edit(m, "длинно " * 2000)
        text = self.post_of(1)["text"]
        self.assertEqual(text.split("\n")[1], EDITED)
        self.assertTrue(text.endswith(bridge_mod.CUT_MARK))

    def test_an_edited_photo_keeps_the_photo_and_gets_the_new_caption(self):
        m = with_attaches(msg(1, DM, PEER, "старая подпись", t=T0 + 1), photo())
        self.incoming(m)
        post = self.post_of(1)
        self.assertIn("photo", post)
        self.edit(m, "новая подпись")
        self.assertEqual(self.wire.changes, [("caption", post["message_id"])])
        self.assertIn("новая подпись", post["text"])
        self.assertEqual(post["text"].split("\n")[1], EDITED)

    def test_a_photo_that_went_as_text_is_edited_as_text(self):
        self.served.failing[photo()["base_url"]] = RuntimeError("cdn away")
        m = with_attaches(msg(1, DM, PEER, "старая", t=T0 + 1), photo())
        self.incoming(m)
        post = self.post_of(1)
        self.assertNotIn("photo", post)
        self.edit(m, "новая")
        self.assertEqual(self.wire.changes, [("text", post["message_id"])])
        self.assertIn("новая", post["text"])

    def test_a_voice_message_is_not_edited(self):
        m = with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice())
        self.incoming(m)
        self.assertIn("voice", self.post_of(1))
        self.edit(m, "что-то")
        self.assertEqual(self.wire.changes, [])

    def test_two_edits_in_a_row_leave_the_last_text(self):
        m = msg(1, DM, PEER, "раз", t=T0 + 1)
        self.incoming(m)
        self.go(self._change({"kind": "edit", "message": {**m, "text": "два", "status": "EDITED"}}))
        self.go(self._change({"kind": "edit", "message": {**m, "text": "три", "status": "EDITED"}}))
        self.go(self.bridge.idle())
        self.assertIn("три", self.post_of(1)["text"])

    def test_a_message_still_waiting_goes_out_once_with_the_new_text(self):
        self.incoming(msg(9, DM, PEER, "открыть тему", t=T0 + 1))
        self.wire.errors = [contract.TelegramError(403)]  # posting stops: the next one waits in the queue
        m = msg(1, DM, PEER, "старый", t=T0 + 2)
        self.incoming(m)
        self.assertTrue(self.bridge._queued_item((DM, 1)), "the message waits in the queue")
        self.edit(m, "новый")
        self.configure(token="123456:NEW-TOKEN")  # posting goes on
        mine = [p for p in self.wire.posts if "старый" in p["text"] or "новый" in p["text"]]
        self.assertEqual(len(mine), 1)
        self.assertIn("новый", self.post_of(1)["text"])
        self.assertIn(EDITED, self.post_of(1)["text"])
        self.assertEqual(self.wire.changes, [], "posted already edited, not corrected afterwards")

    def test_an_edit_while_the_message_is_being_posted_corrects_the_post_right_after(self):
        m = msg(1, DM, PEER, "старый", t=T0 + 1)
        self.incoming(msg(9, DM, PEER, "открыть тему", t=T0 + 1))  # the topic is there already
        self.max.add(m)
        original = EditingTelegram.send_message

        async def send_and_edit(tele, chat_id, text, thread_id=None, reply_to=None):
            if "старый" in text:
                self.bridge.on_change({"kind": "edit", "message": {**m, "text": "новый", "status": "EDITED"}})
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return await original(tele, chat_id, text, thread_id, reply_to)
        EditingTelegram.send_message = send_and_edit
        self.addCleanup(setattr, EditingTelegram, "send_message", original)
        self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())
        self.assertIn("новый", self.post_of(1)["text"])

    def test_a_hidden_sender_gets_no_edits(self):
        m = msg(1, DM, PEER, "старый", t=T0 + 1)
        self.incoming(m)
        self.bridge.links.apply(TG_DM, 555, PEER, True)
        self.edit(m, "новый")
        self.assertEqual(self.wire.changes, [])

    def test_what_the_bridge_never_posted_is_not_edited(self):
        unknown = msg(1, DM, PEER, "не отсюда", t=T0 + 1)
        self.edit(unknown, "правка")
        self.bridge.links.mark(DM, 2, ms(T0 + 2), sender_id=PEER)  # counted in a summary: no post
        self.edit(msg(2, DM, PEER, "из сводки", t=T0 + 2), "правка")
        self.assertEqual(self.wire.changes, [])

    def test_a_short_429_is_waited_out_once(self):
        m = msg(1, DM, PEER, "старый", t=T0 + 1)
        self.incoming(m)
        self.wire.change_errors.append(contract.TelegramError(429, retry_after=3))
        self.edit(m, "новый")
        self.assertIn(3, self.clock.slept)
        self.assertIn("новый", self.post_of(1)["text"])

    def test_a_long_429_is_not_waited_for(self):
        m = msg(1, DM, PEER, "старый", t=T0 + 1)
        self.incoming(m)
        self.wire.change_errors.append(contract.TelegramError(429, retry_after=120))
        self.edit(m, "новый")
        self.assertNotIn(120, self.clock.slept)
        self.assertIn("старый", self.post_of(1)["text"])

    def test_the_log_holds_no_text(self):
        m = msg(1, DM, PEER, "Секретная сумма", t=T0 + 1)
        self.incoming(m)
        self.edit(m, "Новая секретная сумма")
        self.delete(1)
        self.assertNotIn("екретн", self.log.getvalue())


class DeleteTest(EditCase):
    def test_a_post_younger_than_48_hours_is_deleted_and_its_link_is_gone(self):
        self.incoming(msg(1, DM, PEER, "Отправил не туда", t=T0 + 1))
        post = self.post_of(1)
        self.clock.t += 47 * HOUR
        self.delete(1)
        self.assertEqual(self.wire.changes, [("delete", (post["message_id"],))])
        self.assertTrue(post.get("deleted"))
        self.assertIsNone(self.bridge.links.lookup(TG_DM, post["message_id"]))

    def test_an_older_post_loses_its_text_and_says_deleted_without_a_name(self):
        self.incoming(msg(1, DM, PEER, "Паспорт 1234 567890", t=T0 + 1))
        post = self.post_of(1)
        self.clock.t += 49 * HOUR
        self.delete(1)
        self.assertFalse(post.get("deleted"))
        self.assertEqual(post["text"], DELETED)
        self.assertIsNone(self.bridge.links.lookup(TG_DM, post["message_id"]))

    def test_an_older_photo_loses_its_caption(self):
        self.incoming(with_attaches(msg(1, DM, PEER, "подпись с телефоном", t=T0 + 1), photo()))
        post = self.post_of(1)
        self.clock.t += 49 * HOUR
        self.delete(1)
        self.assertEqual(post["text"], DELETED)
        self.assertEqual(self.wire.changes[-1], ("caption", post["message_id"]))

    def test_when_telegram_does_not_delete_the_post_it_is_marked(self):
        self.incoming(msg(1, DM, PEER, "текст", t=T0 + 1))
        post = self.post_of(1)
        self.wire.delete_errors.append(contract.TelegramError(400))
        self.delete(1)
        self.assertEqual(post["text"], DELETED)

    def test_a_post_of_a_bridge_before_this_version_is_marked_too(self):
        self.incoming(with_attaches(msg(1, DM, PEER, "подпись", t=T0 + 1), photo()))
        post = self.post_of(1)
        db = sqlite3.connect(str(self.dir / "bridge.db"))
        db.execute("UPDATE seen SET post_kind = NULL")  # a row written before 0.10.0
        db.commit()
        db.close()
        self.clock.t += 49 * HOUR
        self.delete(1)
        self.assertEqual(post["text"], DELETED)

    def test_a_later_edit_does_not_bring_the_text_back(self):
        m = msg(1, DM, PEER, "Паспорт 1234 567890", t=T0 + 1)
        self.incoming(m)
        post = self.post_of(1)
        self.clock.t += 49 * HOUR
        self.delete(1)
        self.edit(m, "Паспорт 1234 567890, исправил")
        self.assertEqual(post["text"], DELETED)

    def test_a_message_still_waiting_is_never_posted(self):
        self.incoming(msg(9, DM, PEER, "открыть тему", t=T0 + 1))
        self.wire.errors = [contract.TelegramError(403)]  # posting stops: the next one waits in the queue
        self.incoming(msg(1, DM, PEER, "Удалю сейчас", t=T0 + 2))
        self.assertTrue(self.bridge._queued_item((DM, 1)), "the message waits in the queue")
        self.delete(1)
        self.configure(token="123456:NEW-TOKEN")  # posting goes on
        self.assertFalse([p for p in self.wire.posts if "Удалю сейчас" in p["text"]])
        self.assertTrue(self.bridge.links.seen(DM, 1), "handled: a catch-up does not bring it back")

    def test_a_first_message_deleted_while_its_topic_opens_is_never_posted(self):
        self.max.chats[NEW_DM] = new_dialog()  # a new chat: its topic is opened first
        m = msg(1, NEW_DM, OTHER_PERSON, "Удалю сейчас", t=T0 + 1)
        self.max.add(m)
        original = EditingTelegram.create_forum_topic

        async def open_and_delete(tele, chat_id, name):
            self.bridge.on_change({"kind": "delete", "chat_id": NEW_DM, "message_ids": [1], "ttl": False})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return await original(tele, chat_id, name)
        EditingTelegram.create_forum_topic = open_and_delete
        self.addCleanup(setattr, EditingTelegram, "create_forum_topic", original)
        self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())
        self.assertTrue(self.wire.topics, "the topic was opened")
        self.assertFalse([p for p in self.wire.posts if "Удалю сейчас" in p["text"]])
        self.assertTrue(self.bridge.links.seen(NEW_DM, 1))

    def test_a_message_deleted_while_it_is_being_posted_is_deleted_right_after(self):
        m = msg(1, DM, PEER, "Удалю сейчас", t=T0 + 1)
        self.incoming(msg(9, DM, PEER, "открыть тему", t=T0 + 1))
        self.max.add(m)
        original = EditingTelegram.send_message

        async def send_and_delete(tele, chat_id, text, thread_id=None, reply_to=None):
            if "Удалю сейчас" in text:
                self.bridge.on_change({"kind": "delete", "chat_id": DM, "message_ids": [1], "ttl": False})
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return await original(tele, chat_id, text, thread_id, reply_to)
        EditingTelegram.send_message = send_and_delete
        self.addCleanup(setattr, EditingTelegram, "send_message", original)
        self.go(self.bridge.on_message(dict(m)))
        self.go(self.bridge.idle())
        self.assertFalse([p for p in self.shown() if "Удалю сейчас" in p["text"]])

    def test_after_a_gap_the_catch_up_does_not_post_a_deleted_message(self):
        self.max.add({**msg(1, DM, PEER, "Удалённое", t=T0 + 1), "status": "REMOVED"})
        self.max.add(msg(2, DM, PEER, "Живое", t=T0 + 2))
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        texts = "\n".join(p["text"] for p in self.wire.posts)
        self.assertIn("Живое", texts)
        self.assertNotIn("Удалённое", texts)

    def test_a_hidden_senders_old_post_is_deleted_too(self):
        self.incoming(msg(1, DM, PEER, "текст", t=T0 + 1))
        post = self.post_of(1)
        self.bridge.links.apply(TG_DM, 555, PEER, True)
        self.delete(1)
        self.assertTrue(post.get("deleted"))

    def test_a_deletion_of_what_the_bridge_never_posted_writes_nothing(self):
        self.incoming(msg(1, DM, PEER, "текст", t=T0 + 1))
        before = self.bridge.links.last_time(DM)
        self.delete(77, 78)
        self.assertEqual(self.wire.changes, [])
        self.assertFalse(self.bridge.links.seen(DM, 77))
        self.assertEqual(self.bridge.links.last_time(DM), before)

    def test_several_ids_in_one_event(self):
        self.incoming(msg(1, DM, PEER, "раз", t=T0 + 1), msg(2, DM, PEER, "два", t=T0 + 2))
        first, second = self.post_of(1), self.post_of(2)
        self.delete(1, 2)
        self.assertTrue(first.get("deleted") and second.get("deleted"))


class BeforeTheQueueTest(EditCase):
    """MAX changes a message while the bridge still asks MAX for its chat or its sender's name."""

    def setUp(self):
        super().setUp()
        self.max.chats[NEW_DM] = new_dialog()
        self.m = msg(1, NEW_DM, OTHER_PERSON, "Паспорт 1234", t=T0 + 1)

    def during(self, request, *events):
        """`events` arrive while the next MAX `request` (chat, users) is on its way."""
        original = getattr(self.max, request)

        async def slow(arg):
            setattr(self.max, request, original)
            for event in events:
                self.bridge.on_change(event)
            for _ in range(20):
                await asyncio.sleep(0)
            return await original(arg)
        setattr(self.max, request, slow)

    def deletion(self):
        return {"kind": "delete", "chat_id": NEW_DM, "message_ids": [1], "ttl": False}

    def edition(self, text):
        return {"kind": "edit", "message": {**self.m, "text": text, "status": "EDITED"}}

    def shown_texts(self):
        return "\n".join(p["text"] for p in self.shown())

    def deleted_during(self, request):
        self.during(request, self.deletion())
        self.incoming(self.m)
        self.assertFalse([p for p in self.wire.posts if "Паспорт" in p["text"]])
        self.assertTrue(self.bridge.links.seen(NEW_DM, 1), "handled: a catch-up does not bring it back")

    def test_a_message_deleted_while_its_chat_is_looked_up_is_never_posted(self):
        self.deleted_during("chat")

    def test_a_message_deleted_while_its_sender_is_looked_up_is_never_posted(self):
        self.deleted_during("users")

    def test_a_message_deleted_while_the_catch_up_prepares_it_is_never_posted(self):
        self.max.add(self.m)
        self.during("users", self.deletion())
        self.go(self.bridge.on_ready())
        self.go(self.bridge.idle())
        self.assertFalse([p for p in self.wire.posts if "Паспорт" in p["text"]])
        self.assertTrue(self.bridge.links.seen(NEW_DM, 1))

    def test_a_message_edited_before_it_is_queued_ends_with_the_new_text(self):
        self.during("users", self.edition("Паспорт 5678"))
        self.incoming(self.m)
        self.assertIn("Паспорт 5678", self.shown_texts())
        self.assertNotIn("1234", self.shown_texts())

    def test_an_edit_before_the_queue_does_not_undo_a_later_one(self):
        self.bridge._telegram = "refused"  # posting stopped: the message waits in the queue after its lookups
        self.during("users", self.edition("Паспорт 5678"))
        self.incoming(self.m)
        self.change(self.edition("Паспорт 9999"))
        self.configure(token="123456:NEW-TOKEN")
        self.assertIn("Паспорт 9999", self.shown_texts())
        self.assertNotIn("5678", self.shown_texts())

    def test_a_sender_hidden_while_their_topic_opens_is_never_posted(self):
        original = EditingTelegram.create_forum_topic

        async def open_and_hide(tele, chat_id, name):
            self.bridge.links.apply(TG_DM, 555, OTHER_PERSON, True)
            return await original(tele, chat_id, name)
        EditingTelegram.create_forum_topic = open_and_hide
        self.addCleanup(setattr, EditingTelegram, "create_forum_topic", original)
        self.incoming(self.m)
        self.assertFalse([p for p in self.wire.posts if "Паспорт" in p["text"]])
        self.assertTrue(self.bridge.links.seen(NEW_DM, 1))


class LinksTest(unittest.TestCase):
    def test_a_bridge_db_of_0_9_opens_and_its_rows_have_no_post_kind(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bridge.db"
            db = sqlite3.connect(str(path))
            db.execute("CREATE TABLE seen (max_chat_id INTEGER NOT NULL, max_message_id INTEGER NOT NULL, "
                       "time_ms INTEGER NOT NULL, tg_chat_id INTEGER, tg_message_id INTEGER, created REAL NOT NULL, "
                       "max_sender_id INTEGER, PRIMARY KEY (max_chat_id, max_message_id))")
            db.execute("INSERT INTO seen VALUES (1, 2, 3, 4, 5, ?, 6)", (T0,))
            db.commit()
            db.close()
            links = links_mod.Links(path, clock=lambda: T0)
            self.assertEqual(links.post_of(1, 2), {"tg_chat_id": 4, "tg_message_id": 5, "created": T0,
                                                   "post_kind": None})
            links.close()


if __name__ == "__main__":
    unittest.main()
