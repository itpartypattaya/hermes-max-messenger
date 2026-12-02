"""Requirements for a hung sidecar (plan step 7).

What a user relies on:
- a sidecar that accepts a connection and never answers does not hang the agent: `max_send_draft`
  gives up within its deadline (10 s at most), posts nothing and leaves nothing to confirm;
- the confirmation hook (`pre_tool_call`) and the approval hook never talk to the sidecar or the
  network: Hermes runs them inline before every tool call, a slow hook holds the whole agent.
"""
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, FakeCtx, load_plugin

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
hooks = sys.modules[f"{plugin.__name__}.max_messenger.hooks"]
client = sys.modules[f"{plugin.__name__}.max_messenger.client"]
Drafts = sys.modules[f"{plugin.__name__}.max_messenger.drafts"].Drafts

OWNER = "42"
DM = {"platform": "telegram", "chat_type": "dm", "actor_id": OWNER, "session_key": "s1", "cron": ""}
SETTINGS = FakeCtx({"send_enabled": True, "gateway_actor_ids": [OWNER]})


def set_up(data_dir: Path):
    venv_python = data_dir / "venv-python"
    venv_python.write_text("", encoding="utf-8")
    (data_dir / client.SETUP_FILE).write_text(
        json.dumps({"python": client.current_python(), "venv_python": str(venv_python)}), encoding="utf-8")


class DeadlineTest(unittest.TestCase):
    def test_every_sidecar_call_of_a_tool_waits_10_s_at_most(self):
        self.assertLessEqual(tools.CALL_TIMEOUT, 10)

    @unittest.skipUnless(POSIX, "unix sockets")
    def test_a_hung_sidecar_fails_max_send_draft_within_its_deadline(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            data_dir = Path(tmp)
            set_up(data_dir)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(data_dir / client.SOCKET_NAME))
            server.listen(4)
            held = []
            stop = threading.Event()

            def accept_and_say_nothing():
                server.settimeout(0.1)
                while not stop.is_set():
                    try:
                        held.append(server.accept()[0])
                    except OSError:
                        continue

            thread = threading.Thread(target=accept_and_say_nothing, daemon=True)
            thread.start()
            posted, drafts = [], Drafts()
            handlers = tools.make_handlers(lambda: data_dir, SETTINGS.get_config, drafts=drafts,
                                           post_message=posted.append, facts=lambda: dict(DM))
            try:
                with mock.patch.object(tools, "CALL_TIMEOUT", 0.5):  # the real one is 10 s, checked above
                    started = time.monotonic()
                    result = json.loads(handlers["max_send_draft"]({"chat_id": 11, "text": "привет"}))
                    elapsed = time.monotonic() - started
            finally:
                stop.set()
                thread.join()
                for conn in held:
                    conn.close()
                server.close()
            self.assertEqual(result["status"], "sidecar_timeout")
            self.assertLess(elapsed, 0.5 + 0.5)
            self.assertEqual(posted, [])
            self.assertEqual(drafts._by_id, {})


class HookIOTest(unittest.TestCase):
    def test_the_hooks_never_reach_the_sidecar_or_the_network(self):
        drafts = Drafts()
        drafts.create("s1", "ab" * 8, 11, "Олег Петров", 6)
        hook = hooks.make_hooks(lambda: Path("/nonexistent"), SETTINGS.get_config, drafts=drafts,
                                facts=lambda: dict(DM))
        boom = AssertionError("I/O from a hook")
        with mock.patch.object(socket, "socket", side_effect=boom), \
                mock.patch.object(client, "call", side_effect=boom):
            started = time.monotonic()
            verdict = hook["pre_tool_call"](tool_name="max_send_confirm", args={"draft_id": "ab" * 8}, task_id="t")
            hook["post_approval_response"](pattern_key="plugin_rule:max_send:" + "ab" * 8, choice="once")
            for name in ("terminal", "max_send_draft"):
                self.assertIsNone(hook["pre_tool_call"](tool_name=name, args={}, task_id="t"))
            elapsed = time.monotonic() - started
        self.assertEqual(verdict["action"], "approve")
        self.assertLess(elapsed, 0.1)
        self.assertIsNotNone(drafts.consume_approved("ab" * 8, "s1"), "the yes was recorded")


if __name__ == "__main__":
    unittest.main()
