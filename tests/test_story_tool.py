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

    def _photo(self, facts, path, caption):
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
        for part in (b'name="chat_id"', b"42", b'name="message_thread_id"', b"77", b'name="photo"',
                     "подпись".encode("utf-8"), b"\xff\xd8\xff"):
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

        with notice_dir() as path:
            self.assertIs(notice.send_photo("TOKEN-123", "42", None, path, "x", opener=refused), False)
            self.assertIs(notice.send_photo("", "42", None, path, "x", opener=refused), False)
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
