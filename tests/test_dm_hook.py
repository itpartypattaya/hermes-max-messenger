"""Requirements for the bridge hook when the bridge lives in a direct chat with the bot (0.5.0).

The direct chat has one topic per MAX chat (made by the sidecar, rows of `topics` in `bridge.db`);
every other topic of that chat is the person's own conversation with the agent. What a person relies on:
- a message in a topic of the bridge never reaches the model: it goes to that MAX chat (text, a photo,
  a file, a voice message), or gets a short answer saying why not; this holds with the bridge
  switched off, in a topic the bridge replaced, and when the hook cannot read the bridge database;
- any other topic, and the direct chat without a topic, flow to the agent as usual;
- a reply that quotes a message from MAX (a bridge post) never reaches the model, wherever it is typed;
- what goes to MAX is the person's own message, never what the Telegram adapter of Hermes added to it
  (notes with cache paths, the text of a document);
- answers of the hook go to the topic the person wrote in, never to the direct chat without a topic.

The topics and posts are rows of a real `bridge.db` (`sidecar.links`); the sidecar is a fake `call`.
"""
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path

from _helpers import on_loop, plugin_module, sidecar_module

hooks_mod = plugin_module("hooks")
drafts_mod = plugin_module("drafts")
links_mod = sidecar_module("links")

DM = 900100200  # a direct chat with the bot: its id is the person's id
PERSON = str(DM)
STRANGER = "555"
TOPIC_A, TOPIC_B, OLD_TOPIC, OWN_TOPIC = 3001, 3002, 3000, 4001
MAX_A, MAX_B = 11, 12
POST_A, POST_B, SERVICE, REPLY = 7001, 7002, 6999, 7100
MEDIA_KINDS = ("photo", "voice", "audio", "video", "document", "sticker", "video_note", "animation", "contact",
               "location", "poll")


def config(**bridge_over):
    node = {"enabled": True, "chat_id": str(DM), "thread_id": "", "allowed_user_ids": [PERSON], "group_ids": []}
    node.update(bridge_over)
    return lambda key, default=None: {"bridge": node}.get(key, default)


def quoted(message_id=SERVICE, thread_id=TOPIC_A, **media):
    fields = {k: () if k == "photo" else None for k in MEDIA_KINDS}  # python-telegram-bot: no photo is ()
    fields.update(media)
    return types.SimpleNamespace(message_id=message_id, message_thread_id=thread_id, **fields)


def event(text="Буду в 18:00", *, thread_id=TOPIC_A, chat_id=DM, user_id=PERSON, quote="service", own=None,
          caption=None, typed=None, media_urls=(), message_type="text", forward=None, media_group_id=None,
          raw_thread="same", **own_media):
    """An event as the Telegram adapter of Hermes 0.23.4 builds it in a direct chat with topics: every
    message in a topic is a reply to the service message that opened the topic."""
    source = types.SimpleNamespace(chat_id=str(chat_id), thread_id=None if thread_id is None else str(thread_id),
                                   user_id=user_id, chat_type="dm")
    if quote == "service":
        quote = quoted(SERVICE, thread_id) if thread_id is not None else None
    raw_fields = {k: () if k == "photo" else None for k in MEDIA_KINDS}
    raw_fields.update(own_media)
    raw = types.SimpleNamespace(text=text if own is None and not own_media else own, caption=caption,
                                reply_to_message=quote, forward_origin=forward, media_group_id=media_group_id,
                                message_thread_id=thread_id if raw_thread == "same" else raw_thread, **raw_fields)
    e = types.SimpleNamespace(source=source, text=text, message_id=str(REPLY), media_urls=list(media_urls),
                              reply_to_message_id=None if quote is None else str(quote.message_id),
                              message_type=types.SimpleNamespace(value=message_type), raw_message=raw)
    if typed is not None:
        e._telegram_typed_text = typed
    return e


def photo(file_id="ph-big", size=2048):
    return (types.SimpleNamespace(file_id="ph-small", file_size=100),
            types.SimpleNamespace(file_id=file_id, file_size=size))


class Calls:
    def __init__(self, answer=None):
        self.made = []
        self.answer = answer or {"ok": True, "status": "accepted"}

    def __call__(self, data_dir, op, args, timeout):
        self.made.append((op, dict(args), timeout))
        return self.answer


class DmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.db = self.data_dir / "bridge.db"
        links = links_mod.Links(self.db)
        links.add_topic(DM, OLD_TOPIC, MAX_A)
        links.add_topic(DM, TOPIC_A, MAX_A)  # replaces OLD_TOPIC
        links.add_topic(DM, TOPIC_B, MAX_B)
        links.mark(MAX_A, 501, 1_700_000_000_000, tg_chat_id=DM, tg_message_id=POST_A)
        links.mark(MAX_B, 502, 1_700_000_000_001, tg_chat_id=DM, tg_message_id=POST_B)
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
            notify=lambda bridge, reply_to, text, thread_id=None: self.notices.append((thread_id, reply_to, text)),
        )["pre_gateway_dispatch"])

    def said(self):
        return [(op, args) for op, args, _ in self.calls.made]

    def break_db(self, content: bytes):
        for name in ("bridge.db", "bridge.db-wal", "bridge.db-shm"):
            (self.data_dir / name).unlink(missing_ok=True)
        self.db.write_bytes(content)


class RoutingTest(DmCase):
    def test_a_message_in_a_bridge_topic_goes_to_that_max_chat_and_not_to_the_model(self):
        self.assertEqual(self.hook()(event=event())["action"], "skip")
        self.assertEqual(self.said(), [("bridge_say", {"tg_chat_id": DM, "thread_id": TOPIC_A, "tg_message_id": REPLY,
                                                       "text": "Буду в 18:00", "reply_to": None, "file": None})])
        self.assertLessEqual(self.calls.made[0][2], 2)
        self.assertEqual(self.notices, [])

    def test_a_message_without_a_photo_is_not_taken_for_a_photo(self):
        e = event()
        self.assertEqual(e.raw_message.photo, (), "as python-telegram-bot gives it")
        voice = types.SimpleNamespace(file_id="v1", file_size=900)
        self.hook()(event=e)
        self.hook()(event=event("", voice=voice, message_type="voice"))
        self.assertEqual([(args["text"], args["file"]) for _, args in self.said()],
                         [("Буду в 18:00", None), ("", {"kind": "voice", "file_id": "v1", "size": 900})])
        self.assertEqual(self.notices, [])

    def test_own_topics_and_the_chat_without_a_topic_go_to_the_agent(self):
        hook = self.hook()
        for e in (event(thread_id=OWN_TOPIC), event(thread_id=None), event(thread_id=None, quote=None),
                  event(chat_id=DM + 1), event(thread_id=OWN_TOPIC, quote=quoted(9999, OWN_TOPIC)),
                  types.SimpleNamespace()):
            self.assertIsNone(hook(event=e))
        self.assertEqual(self.calls.made, [])
        self.assertEqual(self.notices, [])

    def test_the_rule_holds_with_the_bridge_switched_off(self):
        hook = self.hook(config(enabled=False))
        self.assertEqual(hook(event=event())["action"], "skip")
        self.assertIsNone(hook(event=event(thread_id=OWN_TOPIC)))
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.notices[0][0], TOPIC_A)
        self.assertIn("выключен", self.notices[0][2])

    def test_a_topic_the_bridge_replaced_is_still_kept_from_the_model(self):
        self.assertEqual(self.hook()(event=event(thread_id=OLD_TOPIC))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("замен", self.notices[0][2])

    def test_a_person_not_allowed_gets_nothing_sent(self):
        self.assertEqual(self.hook()(event=event(user_id=STRANGER))["action"], "skip")
        self.assertEqual(self.calls.made, [])

    def test_a_service_event_without_text_or_media_sends_nothing(self):
        self.assertEqual(self.hook()(event=event("", own=""))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(self.notices, [])


class EventShapeTest(DmCase):
    def test_a_bridge_topic_known_only_from_the_message_itself_is_still_the_bridge_s(self):
        e = event(thread_id=None, quote=None, raw_thread=TOPIC_A)
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual([args["thread_id"] for _, args in self.said()], [TOPIC_A])

    def test_topics_that_disagree_send_nothing(self):
        e = event(thread_id=TOPIC_B, raw_thread=TOPIC_A)
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        e = event(thread_id=OWN_TOPIC, raw_thread=TOPIC_A)
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])


class UnreadableDatabaseTest(DmCase):
    def check_closed(self):
        hook = self.hook()
        for thread in (TOPIC_A, OWN_TOPIC):
            self.assertEqual(hook(event=event(thread_id=thread))["action"], "skip", thread)
        self.assertIsNone(hook(event=event(thread_id=None, quote=None)))
        self.assertEqual(self.calls.made, [])
        self.assertEqual([n[0] for n in self.notices], [TOPIC_A, OWN_TOPIC])
        self.assertTrue(all("не обработано" in n[2] for n in self.notices))

    def test_no_database_closes_every_topic(self):
        self.break_db(b"")
        self.db.unlink()
        self.check_closed()
        self.assertFalse(self.db.exists(), "the hook does not create the database")

    def test_an_empty_file_closes_every_topic(self):
        self.break_db(b"")
        self.check_closed()

    def test_a_damaged_file_closes_every_topic(self):
        self.break_db(b"not a database at all" * 100)
        self.check_closed()

    def test_a_database_without_topics_closes_every_topic(self):
        self.break_db(b"")
        db = sqlite3.connect(str(self.db))
        db.execute("CREATE TABLE seen (max_chat_id INTEGER, max_message_id INTEGER, time_ms INTEGER, "
                   "tg_chat_id INTEGER, tg_message_id INTEGER, created REAL)")
        db.commit()
        db.close()
        self.check_closed()

    def test_without_the_topics_of_the_bridge_the_person_is_told_to_start_it(self):
        """A minute later nothing is different: only a start of the sidecar makes `bridge.db` and its `topics`."""
        self.break_db(b"")  # a file without `topics`
        self.hook()(event=event(thread_id=OWN_TOPIC))
        self.db.unlink()    # the sidecar never ran here, or the data dir did not move to a new server
        self.hook()(event=event(thread_id=OWN_TOPIC))
        self.assertEqual(len(self.notices), 2)
        for _, _, text in self.notices:
            self.assertIn("hermes max-messenger start", text)
            self.assertNotIn("через минуту", text)
            self.assertNotIn("выключен", text, "the bridge is on")

    def test_with_the_bridge_off_and_no_database_the_person_hears_both_ways_out(self):
        self.break_db(b"")
        self.db.unlink()
        hook = self.hook(config(enabled=False))
        self.assertEqual(hook(event=event(thread_id=OWN_TOPIC))["action"], "skip", "still kept from the model")
        text = self.notices[0][2]
        for part in ("выключен", "hermes max-messenger start", "bridge.chat_id"):
            self.assertIn(part, text)
        links_mod.Links(self.db).close()  # what a start of the sidecar does, whatever `enabled` says
        self.assertIsNone(hook(event=event(thread_id=OWN_TOPIC)), "the advice works: the topic is the person's again")

    def test_a_locked_database_closes_every_topic(self):
        self.break_db(b"")
        db = sqlite3.connect(str(self.db), isolation_level=None)  # a rollback journal: a writer locks readers out
        db.execute("CREATE TABLE topics (tg_chat_id INTEGER, thread_id INTEGER, max_chat_id INTEGER, "
                   "current INTEGER, intro_message_id INTEGER, created REAL)")
        db.execute("BEGIN EXCLUSIVE")
        try:
            self.check_closed()
            self.assertTrue(all("через минуту" in n[2] for n in self.notices), "a lock passes by itself")
        finally:
            db.execute("ROLLBACK")
            db.close()



class QuotedMaxTest(DmCase):
    def test_a_reply_to_a_bridge_post_from_the_chat_without_a_topic_is_kept_from_the_model(self):
        e = event(thread_id=None, quote=quoted(POST_A, TOPIC_A))
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(self.notices, [], "nothing is posted to the chat without a topic")

    def test_a_reply_to_a_bridge_post_from_an_own_topic_is_kept_from_the_model(self):
        e = event(thread_id=OWN_TOPIC, quote=quoted(POST_A, None))
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual([n[0] for n in self.notices], [OWN_TOPIC])

    def test_a_quote_from_a_bridge_topic_counts_even_when_the_post_is_forgotten(self):
        e = event(thread_id=OWN_TOPIC, quote=quoted(123, TOPIC_B))  # not in `seen` (older than 90 days)
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])

    def test_a_quote_counts_even_when_the_event_lost_its_reply_id(self):
        for e in (event(thread_id=None, quote=quoted(POST_A, None)), event(thread_id=OWN_TOPIC, quote=quoted(POST_A, None))):
            e.reply_to_message_id = None
            self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.break_db(b"")
        e = event(thread_id=None, quote=quoted(POST_A, None))
        e.reply_to_message_id = None
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])

    def test_a_failure_while_reading_the_quote_keeps_the_message_from_the_model(self):
        class Broken:
            text, caption = "текст", None

            @property
            def reply_to_message(self):
                raise RuntimeError("boom")
        e = event(thread_id=OWN_TOPIC)
        e.raw_message = Broken()
        self.assertEqual(self.hook()(event=e)["action"], "skip")

    def test_a_failure_in_the_hook_itself_keeps_a_message_in_a_topic_from_the_model(self):
        def broken_dir():
            raise OSError("no data dir")
        hook = on_loop(hooks_mod.make_hooks(broken_dir, config(), drafts=drafts_mod.Drafts(), call=self.calls,
                                            notify=lambda *a, **k: None)["pre_gateway_dispatch"])
        self.assertEqual(hook(event=event(thread_id=OWN_TOPIC))["action"], "skip")
        self.assertIsNone(hook(event=event(thread_id=None, quote=None)))

    def test_a_message_of_a_bridge_topic_the_hook_cannot_read_says_so(self):
        class Broken:
            reply_to_message = None
            caption = None

            @property
            def text(self):
                raise RuntimeError("boom")
        e = event()
        e.raw_message = Broken()
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual([(n[0], "разобрать" in n[2]) for n in self.notices], [(TOPIC_A, True)])


class CommandTest(DmCase):
    def test_a_line_with_an_exclamation_mark_never_goes_to_max(self):
        for text in ("Привет\n!скрыть", "!что-то", " !вернуть потом"):
            self.assertEqual(self.hook()(event=event(text, quote=quoted(POST_A, TOPIC_A)))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 3)

    def test_a_known_command_as_a_reply_to_a_person_s_message_goes_to_the_sidecar(self):
        self.calls.answer = {"ok": True, "status": "done"}
        self.hook()(event=event("!скрыть", quote=quoted(POST_A, TOPIC_A)))
        self.assertEqual(self.said(), [("bridge_command", {"tg_chat_id": DM, "thread_id": TOPIC_A, "tg_message_id": REPLY,
                                                           "reply_to": POST_A, "command": "hide", "block": False})])

    def test_a_moderator_who_may_not_write_to_max_hides_and_shows_senders_and_sends_nothing(self):
        self.calls.answer = {"ok": True, "status": "done"}
        hook = self.hook(config(allowed_user_ids=[], moderator_ids=[PERSON]))
        for text in ("!скрыть", "!вернуть"):
            self.assertEqual(hook(event=event(text, quote=quoted(POST_A, TOPIC_A)))["action"], "skip")
        self.assertEqual([(op, args["command"]) for op, args in self.said()],
                         [("bridge_command", "hide"), ("bridge_command", "unhide")])
        self.calls.made.clear()
        self.assertEqual(hook(event=event("Буду в 18:00"))["action"], "skip")
        self.assertEqual(hook(event=event("", photo=photo()))["action"], "skip")
        self.assertEqual(hook(event=event("!удалить", quote=quoted(7060, TOPIC_A)))["action"], "skip")
        self.assertEqual(self.calls.made, [], "a moderator writes nothing to MAX and deletes nothing there")

    def test_a_command_without_a_reply_to_a_person_gets_a_hint(self):
        self.hook()(event=event("!скрыть"))
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)

    def test_a_command_as_a_reply_to_an_answer_of_the_bot_goes_to_the_sidecar(self):
        links = links_mod.Links(self.db)
        links.post(DM, 7050, sender_id=5)  # «🚫 …: скрыт. Вернуть — «!вернуть» ответом на это сообщение»
        links.close()
        self.calls.answer = {"ok": True, "status": "done"}
        self.hook()(event=event("!вернуть", quote=quoted(7050, TOPIC_A)))  # a quote in a topic has its thread
        self.assertEqual([(op, args["reply_to"], args["command"]) for op, args in self.said()],
                         [("bridge_command", 7050, "unhide")])

    def test_a_slash_command_gets_a_hint_and_goes_nowhere(self):
        self.assertEqual(self.hook()(event=event("/new"))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertIn("ассистент", self.notices[0][2])

    # -- 0.8.0: `!удалить` on her own message of the topic -----------------------------------
    def test_delete_as_a_reply_to_her_own_message_goes_to_the_sidecar_and_never_to_the_model(self):
        # her own message is neither a bridge post nor a post of the bot: the hook knows it only by its topic
        self.calls.answer = {"ok": True, "status": "accepted"}
        answer = self.hook()(event=event("!удалить", quote=quoted(7060, TOPIC_A)))
        self.assertEqual(answer["action"], "skip")
        self.assertEqual(self.said(), [("bridge_command", {"tg_chat_id": DM, "thread_id": TOPIC_A, "tg_message_id": REPLY,
                                                           "reply_to": 7060, "command": "delete", "block": False})])
        self.assertEqual(self.notices, [])

    def test_delete_of_a_message_from_max_another_topic_or_by_someone_else_goes_nowhere(self):
        for e in (event("!удалить", quote=quoted(POST_A, TOPIC_A)),        # the other person's message
                  event("!удалить", quote=quoted(7060, TOPIC_B)),          # a message of another MAX chat
                  event("!удалить", quote=quoted(7060, TOPIC_A), user_id=STRANGER)):
            self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertIn("!удалить", self.notices[0][2], "the other person's message: the hint says how it works")
        self.assertEqual(len(self.notices), 2, "a stranger gets no answer at all")

    def test_a_lost_answer_of_the_sidecar_to_a_delete_says_check_max_not_not_done(self):
        # the deletion may already be under way: "not done, repeat" would invite a second one
        for status in ("sidecar_timeout", "sidecar_lost"):
            self.notices.clear()
            self.calls.answer = {"ok": False, "status": status}
            self.hook()(event=event("!удалить", quote=quoted(7060, TOPIC_A)))
            self.assertIn("проверьте", self.notices[0][2].lower())
            self.assertNotIn("Повторите", self.notices[0][2])

    def test_the_sidecar_answers_a_delete_itself(self):
        for status in ("accepted", "duplicate", "not_own_message", "not_sent", "already_deleted", "delete_busy"):
            self.calls.answer = {"ok": True, "status": status}
            self.hook()(event=event("!удалить", quote=quoted(7060, TOPIC_A)))
        self.assertEqual(self.notices, [])

    def test_the_hint_names_delete(self):
        self.hook()(event=event("!что-то"))
        self.assertIn("!удалить", self.notices[0][2])


class AttachmentTest(DmCase):
    def test_own_photo_document_video_and_voice_go_to_max(self):
        cases = (
            ({"photo": photo()}, {"kind": "photo", "file_id": "ph-big", "size": 2048}),
            ({"document": types.SimpleNamespace(file_id="doc", file_size=10)}, {"kind": "document", "file_id": "doc", "size": 10}),
            ({"video": types.SimpleNamespace(file_id="vid", file_size=11)}, {"kind": "video", "file_id": "vid", "size": 11}),
            ({"voice": types.SimpleNamespace(file_id="vo", file_size=12)}, {"kind": "voice", "file_id": "vo", "size": 12}),
            ({"audio": types.SimpleNamespace(file_id="au", file_size=13)}, {"kind": "audio", "file_id": "au", "size": 13}),
        )
        for media, file in cases:
            self.calls.made.clear()
            e = event("", own=None, caption=None, media_urls=["/cache/x"], message_type="photo", **media)
            self.assertEqual(self.hook()(event=e)["action"], "skip")
            self.assertEqual(self.calls.made[0][1]["file"], file)

    def test_stickers_round_videos_gifs_and_the_like_do_not_go(self):
        gif = {"animation": types.SimpleNamespace(file_id="g", file_size=1),
               "document": types.SimpleNamespace(file_id="g", file_size=1)}  # Telegram sets both for a GIF
        for media in ({"sticker": object()}, {"video_note": object()}, gif, {"contact": object()},
                      {"location": object()}, {"poll": object()}):
            self.assertEqual(self.hook()(event=event("", **media))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 6)

    def test_an_album_or_several_photos_glued_together_do_not_go(self):
        album = event("", media_group_id="g1", photo=photo(), media_urls=["/c/1"])
        glued = event("", photo=photo(), media_urls=["/c/1", "/c/2"])
        for e in (album, glued):
            self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertTrue(all("по одному" in n[2] for n in self.notices))

    def test_a_text_reply_to_a_voice_post_is_text_not_the_quoted_voice(self):
        note = "\n[Replied-to audio 'voice.ogg' saved at: /home/x/.hermes/cache/audio/a.ogg]"
        e = event("Перезвоню" + note, own="Перезвоню", typed="Перезвоню", message_type="audio",
                  media_urls=["/home/x/.hermes/cache/audio/a.ogg"], quote=quoted(POST_A, TOPIC_A, voice=object()))
        self.hook()(event=e)
        args = self.calls.made[0][1]
        self.assertEqual((args["text"], args["file"], args["reply_to"]), ("Перезвоню", None, POST_A))


class TextTest(DmCase):
    def test_two_texts_glued_together_go_as_one_message_without_a_quote(self):
        e = event("Да\nБуду в 18", own="Да", typed="Да\nБуду в 18", quote=quoted(POST_A, TOPIC_A))
        self.hook()(event=e)
        args = self.calls.made[0][1]
        self.assertEqual((args["text"], args["reply_to"]), ("Да\nБуду в 18", None))

    def test_a_glue_the_hook_cannot_tell_apart_does_not_go(self):
        e = event("Да\nБуду в 18", own="Да")  # no typed text recorded
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertIn("по одному", self.notices[0][2])

    def test_a_text_then_a_photo_go_as_one_message_with_the_caption(self):
        e = event("Смотри\n\nЭто чек", caption="Это чек", photo=photo(), media_urls=["/c/1"], message_type="photo")
        self.hook()(event=e)
        args = self.calls.made[0][1]
        self.assertEqual((args["text"], args["file"]["kind"]), ("Смотри\n\nЭто чек", "photo"))

    def test_a_document_caption_never_carries_the_file_text(self):
        e = event("Содержимое файла: секрет\n\nДоговор", caption="Договор",
                  document=types.SimpleNamespace(file_id="d", file_size=5), media_urls=["/c/1"], message_type="document")
        e._telegram_caption_text = "Договор"
        self.hook()(event=e)
        self.assertEqual(self.calls.made[0][1]["text"], "Договор")

    def test_a_photo_replying_to_a_voice_post_sends_its_own_caption_without_the_cache_note(self):
        e = event("Вот\n[Replied-to audio 'v.ogg' saved at: /cache/a.ogg]", caption="Вот", photo=photo(),
                  media_urls=["/c/1", "/cache/a.ogg"], message_type="photo",
                  quote=quoted(POST_A, TOPIC_A, voice=object()))
        self.hook()(event=e)
        self.assertEqual(self.calls.made[0][1]["text"], "Вот")


    def test_a_note_of_hermes_about_a_file_it_could_not_take_never_goes_to_max(self):
        # shapes of the Telegram adapter of Hermes 0.23.4 and 1.0.8 when it keeps no copy of the file
        document = types.SimpleNamespace(file_id="d", file_size=900)
        failed = ("[The user attempted to send a attachment 'CV.pdf' but it could not be downloaded (TimedOut); they "
                  "have been asked to retry.]")
        too_big = "Document 'CV.pdf' is too large or its size could not be verified. Maximum: 20 MB."
        for note in (failed, too_big):
            for before, caption, sent in (("", "", ""), ("", "Моё резюме", "Моё резюме"), ("", "CV", "CV"),
                                          ("Смотрите", "", "Смотрите"),
                                          ("Смотрите", "Моё резюме", "Смотрите\n\nМоё резюме"),
                                          ("", "Два\n\nабзаца", "Два\n\nабзаца")):
                with self.subTest(note=note[:20], before=before, caption=caption):
                    self.calls.made.clear()
                    text = "\n\n".join(p for p in (before, caption, note) if p)
                    self.hook()(event=event(text, caption=caption or None, document=document, message_type="document"))
                    self.assertEqual([(a["text"], a["file"]["file_id"]) for _, a in self.said()], [(sent, "d")])


def text_link(text, words, url="https://example.org/x"):
    """The entity Telegram gives for `words` of `text` with a link behind them: offsets in UTF-16 units."""
    units = lambda s: len(s.encode("utf-16-le")) // 2  # noqa: E731
    return types.SimpleNamespace(type="text_link", offset=units(text[:text.index(words)]), length=units(words), url=url)


class HiddenLinkTest(DmCase):
    """A word with a link behind it: the adapter writes the address after it into the text of the event."""

    OWN, SEEN = "😀 Подробности на сайте, жду", "😀 Подробности на сайте (https://example.org/x), жду"

    def linked(self, **over):
        e = event(self.SEEN, own=self.OWN, **over)
        e.raw_message.entities = [text_link(self.OWN, "сайте")]
        return e

    def test_it_goes_to_max_with_the_address_and_keeps_its_quote(self):
        self.hook()(event=self.linked())
        self.hook()(event=self.linked(typed=self.SEEN, quote=quoted(POST_A, TOPIC_A)))
        self.assertEqual([(a["text"], a["reply_to"]) for _, a in self.said()], [(self.SEEN, None), (self.SEEN, POST_A)])
        self.assertEqual(self.notices, [])

    def test_a_forward_with_it_goes_too(self):
        user = types.SimpleNamespace(first_name="Анна", last_name=None, is_bot=False)
        self.hook()(event=self.linked(typed=self.SEEN, forward=types.SimpleNamespace(type="user", sender_user=user)))
        self.assertEqual([a["text"] for _, a in self.said()], ["Переслано от Анна\n" + self.SEEN])

    def test_a_caption_with_it_goes_with_the_address(self):
        e = event(self.SEEN, caption=self.OWN, photo=photo(), media_urls=["/c/1"], message_type="photo")
        e.raw_message.caption_entities = [text_link(self.OWN, "сайте")]
        self.hook()(event=e)
        self.assertEqual([a["text"] for _, a in self.said()], [self.SEEN])

    def test_texts_glued_to_it_are_still_told_apart(self):
        e = event(self.SEEN + "\nещё", own=self.OWN)
        e.raw_message.entities = [text_link(self.OWN, "сайте")]
        self.hook()(event=e)
        self.assertEqual(self.calls.made, [])
        self.assertIn("по одному", self.notices[0][2])


class QuoteTest(DmCase):
    def test_a_reply_to_a_post_of_this_chat_goes_as_a_reply_in_max(self):
        self.hook()(event=event("Да", quote=quoted(POST_A, TOPIC_A)))
        self.assertEqual(self.calls.made[0][1]["reply_to"], POST_A)

    def test_a_reply_to_a_post_of_another_max_chat_does_not_go(self):
        self.assertEqual(self.hook()(event=event("Да", quote=quoted(POST_B, TOPIC_B)))["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)

    def test_a_reply_to_an_answer_of_the_bot_in_another_topic_does_not_go(self):
        links = links_mod.Links(self.db)
        links.post(DM, 7060, sender_id=5)
        links.close()
        for text in ("Да", "!вернуть"):
            self.assertEqual(self.hook()(event=event(text, quote=quoted(7060, TOPIC_B)))["action"], "skip")
        self.assertEqual(self.calls.made, [])

    def test_a_quote_from_the_topic_of_another_max_chat_does_not_go_even_when_forgotten(self):
        e = event("Да", quote=quoted(123, TOPIC_B))  # a message of TOPIC_B no longer in `seen`
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertEqual(len(self.notices), 1)


class ForwardTest(DmCase):
    def test_a_forwarded_message_says_whom_it_is_from(self):
        user = types.SimpleNamespace(first_name="Анна", last_name="Смирнова", is_bot=False)
        self.hook()(event=event("Новый адрес", forward=types.SimpleNamespace(type="user", sender_user=user)))
        self.assertEqual(self.calls.made[0][1]["text"], "Переслано от Анна Смирнова\nНовый адрес")

    def test_a_forward_from_a_hidden_sender_is_marked_too(self):
        self.hook()(event=event("Текст", forward=types.SimpleNamespace(type="hidden_user", sender_user_name=None)))
        self.assertEqual(self.calls.made[0][1]["text"], "Переслано\nТекст")

    def test_a_forwarded_bridge_post_does_not_go(self):
        bot = types.SimpleNamespace(first_name="Мост", last_name=None, is_bot=True)
        e = event("👤 Анна · личный\nПривет", forward=types.SimpleNamespace(type="user", sender_user=bot))
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])
        self.assertIn("скопируйте", self.notices[0][2])

    def test_a_forward_glued_to_other_text_does_not_go(self):
        user = types.SimpleNamespace(first_name="Анна", last_name=None, is_bot=False)
        e = event("Смотри\nНовый адрес", own="Новый адрес", typed="Смотри\nНовый адрес",
                  forward=types.SimpleNamespace(type="user", sender_user=user))
        self.assertEqual(self.hook()(event=e)["action"], "skip")
        self.assertEqual(self.calls.made, [])


class SidecarAnswerTest(DmCase):
    def run_with(self, status):
        self.calls.answer = {"ok": status in ("accepted", "duplicate"), "status": status}
        self.notices.clear()
        self.kicks.clear()
        self.assertEqual(self.hook()(event=event())["action"], "skip")

    def test_the_sidecar_answers_itself_when_it_took_the_message(self):
        for status in ("accepted", "duplicate", "refused", "not_a_bridge_thread"):
            self.run_with(status)
            self.assertEqual(self.notices, [], status)

    def test_a_sidecar_without_settings_is_given_them_and_the_person_told_to_retry(self):
        self.run_with("bridge_not_ready")
        self.assertEqual(self.kicks[-1], True)
        self.assertIn("запускается", self.notices[0][2])

    def test_a_lost_answer_says_the_outcome_is_unknown(self):
        for status in ("sidecar_timeout", "sidecar_lost"):
            self.run_with(status)
            self.assertIn("неизвест", self.notices[0][2])

    def test_a_sidecar_that_is_down_says_not_sent(self):
        self.run_with("sidecar_incompatible")  # an old one, left running over an update of the plugin
        self.assertIn("hermes max-messenger stop\nhermes max-messenger start", self.notices[0][2])
        self.run_with("sidecar_down")
        self.assertIn("Не отправлено", self.notices[0][2])
        self.assertIn("hermes max-messenger start", self.notices[0][2])
        self.assertNotIn("позже", self.notices[0][2])
        self.assertEqual(self.notices[0][0], TOPIC_A)


class LinksTopicsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "bridge.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_replaced_topic_keeps_its_row_and_only_the_new_one_is_current(self):
        links = links_mod.Links(self.path)
        links.add_topic(DM, OLD_TOPIC, MAX_A)
        links.add_topic(DM, TOPIC_A, MAX_A)
        self.assertEqual(links.topic_of(DM, MAX_A)["thread_id"], TOPIC_A)
        self.assertEqual(links.chat_of(DM, OLD_TOPIC), {"max_chat_id": MAX_A, "current": False})
        self.assertEqual(links.chat_of(DM, TOPIC_A), {"max_chat_id": MAX_A, "current": True})
        with self.assertRaises(sqlite3.IntegrityError):
            links.add_topic(DM, TOPIC_A, MAX_B)  # one topic never stands for two MAX chats
        links.close()

    def test_topics_are_never_dropped_as_old(self):
        links = links_mod.Links(self.path, clock=lambda: 0.0)
        links.add_topic(DM, TOPIC_A, MAX_A)
        links.close()
        links = links_mod.Links(self.path)
        self.assertIsNotNone(links.chat_of(DM, TOPIC_A))
        links.close()

    def test_the_first_post_of_a_topic_is_remembered(self):
        links = links_mod.Links(self.path)
        links.add_topic(DM, TOPIC_A, MAX_A)
        self.assertIsNone(links.topic_of(DM, MAX_A)["intro_message_id"])
        links.set_intro(DM, TOPIC_A, 77)
        self.assertEqual(links.topic_of(DM, MAX_A)["intro_message_id"], 77)
        links.close()

    def test_a_bridge_db_of_0_4_gets_the_topics_table_on_open(self):
        db = sqlite3.connect(str(self.path))
        db.execute("CREATE TABLE seen (max_chat_id INTEGER NOT NULL, max_message_id INTEGER NOT NULL, "
                   "time_ms INTEGER NOT NULL, tg_chat_id INTEGER, tg_message_id INTEGER, created REAL NOT NULL, "
                   "max_sender_id INTEGER, PRIMARY KEY (max_chat_id, max_message_id))")
        db.commit()
        db.close()
        links_mod.Links(self.path).close()
        db = sqlite3.connect(str(self.path))
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        db.close()
        self.assertIn("topics", tables)


if __name__ == "__main__":
    unittest.main()
