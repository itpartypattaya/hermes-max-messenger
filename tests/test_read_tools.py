"""Requirements for the read tools in the plugin: max_me, max_chats, max_history, max_status (plan step 6).

What a user relies on:
- a read tool asks the sidecar only after the access gate let it through and the sidecar is set
  up; it passes only the arguments it knows (nothing the model invents reaches MAX);
- it never waits on the sidecar longer than its own deadline (a hung sidecar must not hang the agent);
- the agent sees the sidecar's answer, without protocol envelope fields.
The sidecar is replaced by a recording `call`; the gate and setup check are the real ones.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import load_plugin

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
client = sys.modules[f"{plugin.__name__}.max_messenger.client"]
Drafts = sys.modules[f"{plugin.__name__}.max_messenger.drafts"].Drafts

SETTINGS = {"gateway_actor_ids": ["42"], "gateway_dm_only": True}
ALLOWED = {"platform": "telegram", "chat_type": "dm", "actor_id": "42", "session_key": "s1", "cron": ""}


def get_config(key, default=None):
    return SETTINGS.get(key, default)


class RecordingSidecar:
    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or {"proto": 1, "id": "r1", "ok": True, "status": "ok", "chats": []}

    def __call__(self, data_dir, op, args, timeout):
        self.calls.append((op, args, timeout))
        return dict(self.answer)


class ReadToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        venv_python = self.data_dir / "venv-python"
        venv_python.write_text("", encoding="utf-8")
        (self.data_dir / client.SETUP_FILE).write_text(
            json.dumps({"python": client.current_python(), "venv_python": str(venv_python)}), encoding="utf-8")
        self.sidecar = RecordingSidecar()
        self.facts = dict(ALLOWED)

    def tearDown(self):
        self.tmp.cleanup()

    def handlers(self):
        return tools.make_handlers(lambda: self.data_dir, get_config, drafts=Drafts(),
                                   post_message=lambda text: None, facts=lambda: self.facts, call=self.sidecar)

    def test_each_read_tool_asks_its_operation_with_known_arguments_only(self):
        h = self.handlers()
        h["max_me"]({"anything": 1})
        h["max_chats"]({"before_ms": 5, "chat_id": 9})
        h["max_history"]({"chat_id": 7, "before_ms": 3, "text": "send this", "backward": 1000})
        h["max_status"]({})
        self.assertEqual([(op, args) for op, args, _ in self.sidecar.calls],
                         [("me", {}), ("chats", {"before_ms": 5}),
                          ("history", {"chat_id": 7, "before_ms": 3}), ("status", {})])

    def test_no_read_tool_waits_longer_than_its_deadline(self):
        h = self.handlers()
        for name, args in (("max_me", {}), ("max_chats", {}), ("max_history", {"chat_id": 7}), ("max_status", {})):
            h[name](args)
        self.assertTrue(all(0 < timeout <= 10 for _, _, timeout in self.sidecar.calls))

    def test_the_agent_sees_the_answer_without_the_envelope(self):
        self.sidecar.answer = {"proto": 1, "id": "r1", "ok": True, "status": "ok",
                               "chats": [{"chat_id": 1, "title": "Олег"}], "next_before_ms": None}
        answer = json.loads(self.handlers()["max_chats"]({}))
        self.assertEqual(answer["chats"], [{"chat_id": 1, "title": "Олег"}])
        self.assertNotIn("proto", answer)
        self.assertNotIn("id", answer)

    def test_a_refused_context_never_reaches_the_sidecar(self):
        self.facts = {**ALLOWED, "chat_type": "group"}
        h = self.handlers()
        for name in ("max_me", "max_chats", "max_history", "max_status"):
            self.assertEqual(json.loads(h[name]({"chat_id": 7}))["status"], "refused", name)
        self.assertEqual(self.sidecar.calls, [])

    def test_max_download_asks_download_with_known_arguments_only(self):
        self.handlers()["max_download"]({"chat_id": 7, "message_id": 77, "index": 1, "path": "/etc/passwd",
                                         "url": "https://evil.example", "limit": 10**12})
        self.assertEqual([(op, args) for op, args, _ in self.sidecar.calls],
                         [("download", {"chat_id": 7, "message_id": 77, "index": 1})])

    def test_a_download_is_waited_for_longer_than_the_sidecar_works_on_it_but_not_forever(self):
        # 0.7.0: a CV of 20 MB takes longer than a read; a download the sidecar finishes within its own
        # limits must not be reported to the agent as lost. A hung sidecar still must not hang the agent.
        download = sys.modules[f"{plugin.__name__}.sidecar.download"]
        self.handlers()["max_download"]({"chat_id": 7, "message_id": 77, "index": 0})
        (_, _, timeout), = self.sidecar.calls
        self.assertGreater(timeout, download.WORST)
        self.assertLessEqual(timeout, 90)

    def test_a_refused_context_never_downloads(self):
        self.facts = {**ALLOWED, "actor_id": "13"}
        answer = json.loads(self.handlers()["max_download"]({"chat_id": 7, "message_id": 77, "index": 0}))
        self.assertEqual(answer["status"], "refused")
        self.assertEqual(self.sidecar.calls, [])

    def test_without_setup_the_sidecar_is_not_asked(self):
        (self.data_dir / client.SETUP_FILE).unlink()
        answer = json.loads(self.handlers()["max_history"]({"chat_id": 7}))
        self.assertEqual(answer["status"], "not_set_up")
        self.assertEqual(self.sidecar.calls, [])


if __name__ == "__main__":
    unittest.main()
