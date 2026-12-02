"""Requirements for `max_story_draft` in the plugin (0.9.0): a story of the account takes the two steps of a send.

What a person relies on:
- before any yes, the chat shows the story picture itself (not a description of it), with the link, the site
  it leads to (a punycode host decoded and flagged), and who sees it for how long;
- a picture that did not reach the chat leaves nothing to confirm;
- the card names the action and the site; one yes is one story; nothing is published before it;
- stories have their own switch (`stories_enabled`, off by default) on top of `send_enabled`, and turning
  either off stops a pending story at the card; the same gate as sending;
- the tool never waits on the sidecar forever, but long enough for ffmpeg and an upload.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _fake_max import FakeConnection
from _helpers import load_plugin, sidecar_module
import test_send_and_bridge
from test_send_and_bridge import DM, Harness, local
from test_sidecar_story import LINK, FakeFfmpeg, StoryMax, png

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
notice = sys.modules[f"{plugin.__name__}.max_messenger.notice"]
story = sidecar_module("story")
send = sidecar_module("send")
journal_mod = sidecar_module("journal")
protocol = sidecar_module("protocol")

CHAT = {**DM, "chat_id": "42", "thread_id": "77"}


def setUpModule():
    # the harness keeps its data dirs in a folder of `test_send_and_bridge`, which removes it when its own
    # tests end: this module gets a folder of its own
    test_send_and_bridge._TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


def tearDownModule():
    test_send_and_bridge._TMP.cleanup()


class StoryHarness(Harness):
    def __init__(self, settings=None, photo_ok=True, facts=None):
        super().__init__(settings={"stories_enabled": True, **(settings or {})}, facts=facts or CHAT, max_=StoryMax())
        self.ffmpeg = FakeFfmpeg()
        self.sender = send.Sender(FakeConnection(self.max), journal_mod.Journal(self.journal_path), clock=self.wall,
                                  stories=story.Stories(self.data_dir / "stories", run=self.ffmpeg,
                                                        which=lambda name: f"/usr/bin/{name}"))
        self.dispatcher = protocol.Dispatcher({"prepare": self.sender.prepare, "send": self.sender.send,
                                               "cancel": self.sender.cancel, "outcome": self.sender.outcome,
                                               "prepare_story": self.sender.prepare_story})
        self.photos, self.photo_ok = [], photo_ok
        self.handlers = tools.make_handlers(lambda: self.data_dir, self.settings.get_config, drafts=self.drafts,
                                            post_message=self._post, facts=lambda: self.facts, call=self._call,
                                            post_photo=self._photo)
        self.picture = self.data_dir / "vacancy.png"
        self.picture.write_bytes(png())

    def _photo(self, facts, path, caption, digest=None):
        self.photos.append((facts.get("chat_id"), facts.get("thread_id"), path, caption))
        return self.photo_ok

    def story(self, **args):
        return json.loads(self.handlers["max_story_draft"]({"image_path": str(self.picture), "link": LINK, **args}))


class StoryToolTest(unittest.TestCase):
    def test_stories_need_their_own_switch_and_sending_on(self):
        for settings, status in (({"stories_enabled": False}, "stories_disabled"),
                                 ({"send_enabled": False}, "send_disabled")):
            h = StoryHarness(settings=settings)
            self.assertEqual(h.story()["status"], status)
            self.assertEqual((h.calls, h.photos, h.posted, h.max.published), ([], [], [], []))

    def test_the_preview_is_the_story_picture_itself_with_the_link_and_who_sees_it(self):
        h = StoryHarness()
        result = h.story()
        self.assertEqual(result["status"], "draft_ready")
        (chat, thread, path, caption), = h.photos
        self.assertEqual((chat, thread), ("42", "77"), "the picture goes to the chat and topic of this session")
        self.assertEqual(Path(path).parent, h.data_dir / "stories", "the frozen story picture, not the agent's file")
        self.assertIn("#" + result["draft_id"][:6], caption)
        self.assertIn("сторис", caption.lower())
        self.assertIn(LINK, caption)
        self.assertIn("hh.ru", caption)
        self.assertIn("48", caption)
        self.assertIn("контакт", caption)
        self.assertLessEqual(len(caption), 1024, "Telegram's caption limit")
        self.assertEqual((h.posted, h.max.published), ([], []))

    def test_a_picture_that_did_not_reach_the_chat_leaves_nothing_to_confirm(self):
        h = StoryHarness(photo_ok=False)
        result = h.story()
        self.assertEqual(result["status"], "preview_failed")
        self.assertIn("cancelled", sum(h.sidecar_states().values(), []))
        self.assertEqual(h.max.published, [])

    def test_one_yes_on_the_card_is_one_story(self):
        h = StoryHarness()
        draft_id = h.story()["draft_id"]
        verdict = h.hook(draft_id)
        self.assertEqual((verdict["action"], verdict["rule_key"]), ("approve", f"max_send:{draft_id}"))
        self.assertIn("сторис", verdict["message"].lower())
        self.assertIn("hh.ru", verdict["message"])
        self.assertNotIn("\n", verdict["message"])
        self.assertLessEqual(len(verdict["message"]), 400)
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "sent_verified")
        self.assertEqual(len(h.max.published), 1)
        self.assertEqual(h.confirm(draft_id)["status"], "not_confirmed")

    def test_turning_stories_off_stops_a_pending_story_at_the_card(self):
        h = StoryHarness()
        draft_id = h.story()["draft_id"]
        h.answer(draft_id, "once")
        h.settings.settings["stories_enabled"] = False
        self.assertEqual(h.hook(draft_id)["action"], "block")
        self.assertEqual(h.confirm(draft_id)["status"], "stories_disabled")
        self.assertEqual(h.max.published, [])

    def test_a_punycode_site_is_shown_decoded_and_flagged(self):
        h = StoryHarness()
        draft_id = h.story(link="https://xn--d1acpjx3f.xn--p1ai/vacancy")["draft_id"]
        caption = h.photos[0][3]
        self.assertIn("яндекс.рф", caption)
        self.assertIn("⚠️", caption)
        self.assertIn("яндекс.рф", h.hook(draft_id)["message"])

    def test_stories_are_drafted_only_in_a_direct_chat(self):
        # review: the picture is shown before any yes; in a group it would show a file to the group
        h = StoryHarness(settings={"gateway_dm_only": False}, facts={**CHAT, "chat_type": "group"})
        self.assertEqual(h.story()["status"], "refused")
        self.assertEqual((h.calls, h.photos), ([], []))

    def test_a_caption_over_telegram_s_limit_is_refused_before_anything_is_shown(self):
        h = StoryHarness()
        real = notice.CAPTION_LIMIT
        notice.CAPTION_LIMIT = 100  # any caption of a story is longer: the check itself is what is tested
        try:
            result = h.story()
        finally:
            notice.CAPTION_LIMIT = real
        self.assertEqual(result["status"], "too_long")
        self.assertEqual(h.photos, [])
        self.assertIn("cancelled", sum(h.sidecar_states().values(), []))

    def test_the_card_keeps_the_end_of_a_long_site_name(self):
        h = StoryHarness()
        draft_id = h.story(link="https://hh.ru." + "a" * 60 + ".evil.com/x")["draft_id"]
        card = h.hook(draft_id)["message"]
        self.assertIn("evil.com", card, "the registrable part of the host stays on the card")

    def test_a_picture_changed_between_draft_and_preview_is_not_shown(self):
        posted = []
        h = StoryHarness()

        def ok(request, timeout):
            posted.append(request.full_url)

            class Answer:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return b'{"ok": true}'
            return Answer()

        def swap_then_show(facts, path, caption, digest=None):
            Path(path).chmod(0o600)
            Path(path).write_bytes(b"\xff\xd8\xff another picture")
            return notice.send_photo("TOKEN", "42", "77", path, caption, digest=digest, opener=ok)

        h.handlers = tools.make_handlers(lambda: h.data_dir, h.settings.get_config, drafts=h.drafts,
                                         post_message=h._post, facts=lambda: h.facts, call=h._call,
                                         post_photo=swap_then_show)
        self.assertEqual(h.story()["status"], "preview_failed")
        self.assertEqual(posted, [], "a picture other than the frozen one is never shown")

    def test_the_default_preview_goes_to_the_chat_and_topic_of_the_turn_with_the_bot_token(self):
        h = StoryHarness()
        seen = []
        real_send, real_secret = tools.notice.send_photo, tools.hermes_secret
        tools.notice.send_photo = lambda *a, **k: seen.append((a, k)) or True
        tools.hermes_secret = lambda name: "TOKEN-123" if name == "TELEGRAM_BOT_TOKEN" else None
        try:
            h.handlers = tools.make_handlers(lambda: h.data_dir, h.settings.get_config, drafts=h.drafts,
                                             post_message=h._post, facts=lambda: h.facts, call=h._call)
            self.assertEqual(h.story()["status"], "draft_ready")
        finally:
            tools.notice.send_photo, tools.hermes_secret = real_send, real_secret
        (args, kwargs), = seen
        self.assertEqual(args[:3], ("TOKEN-123", "42", "77"))
        self.assertTrue(kwargs.get("digest"))

    def test_after_a_publish_of_unknown_outcome_the_next_picture_says_check_max_first(self):
        h = StoryHarness()
        h.max.story_error = TimeoutError()
        draft_id = h.story()["draft_id"]
        h.answer(draft_id, "once")
        self.assertEqual(h.confirm(draft_id)["status"], "unknown")
        h.max.story_error = None
        h.story()
        self.assertIn("неясным исходом", h.photos[-1][3])
        self.assertNotIn("неясным исходом", h.photos[0][3])

    def test_a_story_without_a_link_says_so(self):
        h = StoryHarness()
        args = {"image_path": str(h.picture)}
        result = json.loads(h.handlers["max_story_draft"](args))
        self.assertEqual(result["status"], "draft_ready")
        self.assertIn("без ссылки", h.photos[0][3].lower())

    def test_wrong_arguments_and_wrong_places_never_reach_the_sidecar(self):
        h = StoryHarness()
        for args in ({"image_path": 5}, {"image_path": ""}, {"image_path": str(h.picture), "link": 5}, {}):
            self.assertEqual(json.loads(h.handlers["max_story_draft"](args))["status"], "invalid_arguments", args)
        group = StoryHarness(facts={**CHAT, "chat_type": "group"})
        self.assertEqual(group.story()["status"], "refused")
        tui = StoryHarness(settings={"allow_local_sessions": True}, facts=local("tui"))
        self.assertEqual((tui.story()["status"], tui.story().get("reason")), ("refused", "send_unsupported_surface"))
        for x in (h, group, tui):
            self.assertEqual((x.calls, x.photos), ([], []))

    def test_the_tool_waits_long_enough_for_ffmpeg_and_an_upload_but_not_forever(self):
        h = StoryHarness()
        draft_id = h.story()["draft_id"]
        h.answer(draft_id, "once")
        h.confirm(draft_id)
        waits = {op: timeout for op, _, timeout in h.calls}
        self.assertGreater(waits["prepare_story"], story.PREPARE_WORST)
        self.assertGreater(waits["send"], story.PUBLISH_TIMEOUT)
        self.assertLessEqual(max(waits.values()), 90)


class SendPhotoTest(unittest.TestCase):
    """The Bot API call that shows the picture: multipart `sendPhoto` to the chat and topic, never raising."""

    def test_the_picture_goes_with_its_caption_to_the_topic_and_only_ok_counts(self):
        sent = []

        def opener(request, timeout):
            sent.append((request.full_url, request.data, timeout))

            class Answer:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"ok": True}).encode()
            return Answer()

        with notice_dir() as path:
            self.assertIs(notice.send_photo("TOKEN-123", "42", "77", path, "подпись", opener=opener), True)
        (url, body, timeout), = sent
        self.assertTrue(url.endswith("/botTOKEN-123/sendPhoto"))
        # each field with its own value (review: 42 and 77 swapped would pass a loose check), the whole picture
        for part in (b'name="chat_id"\r\n\r\n42\r\n', b'name="message_thread_id"\r\n\r\n77\r\n',
                     b'name="caption"\r\n\r\n' + "подпись".encode("utf-8") + b"\r\n",
                     b'filename="story.jpg"\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xff\xe0story\r\n'):
            self.assertIn(part, body)
        self.assertLessEqual(timeout, 30)

    def test_a_refusal_or_a_failure_is_false_and_never_raises(self):
        def refused(request, timeout):
            raise OSError("network down TOKEN-123")

        def not_ok(request, timeout):
            class Answer:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"ok": False, "description": "Bad Request: chat not found"}).encode()
            return Answer()

        with notice_dir() as path:
            self.assertIs(notice.send_photo("TOKEN-123", "42", None, path, "x", opener=not_ok), False)

        with notice_dir() as path, self.assertLogs("max_messenger.notice", level="WARNING") as logs:
            self.assertIs(notice.send_photo("TOKEN-123", "42", None, path, "x", opener=refused), False)
            self.assertIs(notice.send_photo("", "42", None, path, "x", opener=refused), False)
        self.assertFalse(any("TOKEN-123" in line for line in logs.output), logs.output)
        self.assertIs(notice.send_photo("TOKEN-123", "42", None, "/no/such/file.jpg", "x", opener=refused), False)


class notice_dir:
    def __enter__(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "story.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe0story")
        return str(path)

    def __exit__(self, *a):
        self.tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
