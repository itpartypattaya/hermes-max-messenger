"""Requirements for the 0.1.0 skeleton (plan step 1).

What a user needs from it before any MAX code exists:
- Hermes can load and validate the plugin with no venv, no session and no network;
- every declared tool and hook is really registered (catalog CI checks the drift);
- a tool never throws and never starts anything: it says what is missing
  (not set up, set up by another Python, sidecar not running);
- nothing can be sent: the confirm hook blocks, the send tools refuse.
"""
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers import FakeCtx, load_plugin, manifest_list

plugin = load_plugin()
tools = sys.modules[f"{plugin.__name__}.max_messenger.tools"]
client = sys.modules[f"{plugin.__name__}.max_messenger.client"]
hooks = sys.modules[f"{plugin.__name__}.max_messenger.hooks"]
cli = sys.modules[f"{plugin.__name__}.max_messenger.cli"]

ALL_TOOLS = ["max_me", "max_chats", "max_history", "max_send_draft", "max_send_confirm", "max_status"]
ARGS = {
    "max_me": {},
    "max_chats": {},
    "max_history": {"chat_id": 1},
    "max_send_draft": {"chat_id": 1, "text": "hi"},
    "max_send_confirm": {"draft_id": "d"},
    "max_status": {},
}


def _no_network(*args, **kwargs):
    raise AssertionError("the plugin opened a network connection")


def _no_spawn(*args, **kwargs):
    raise AssertionError("the plugin started a process")


class RegisterTest(unittest.TestCase):
    def test_registers_exactly_what_the_manifest_declares(self):
        ctx = FakeCtx()
        with mock.patch.object(socket.socket, "connect", _no_network), \
             mock.patch.object(subprocess, "Popen", _no_spawn):
            plugin.register(ctx)
        self.assertEqual(sorted(ctx.tools), sorted(manifest_list("provides_tools")))
        self.assertEqual(sorted(ctx.tools), sorted(ALL_TOOLS))
        self.assertEqual(sorted(ctx.hooks), sorted(manifest_list("provides_hooks")))
        self.assertIn("max-messenger", ctx.cli)
        self.assertIn("max-messenger", ctx.skills)
        self.assertTrue(ctx.skills["max-messenger"].is_file())

    def test_every_schema_names_its_tool_and_requires_only_known_params(self):
        ctx = FakeCtx()
        plugin.register(ctx)
        for name, entry in ctx.tools.items():
            schema = entry["schema"]
            self.assertEqual(schema["name"], name)
            self.assertGreater(len(schema["description"]), 40, name)
            props = schema["parameters"]["properties"]
            for required in schema["parameters"].get("required", []):
                self.assertIn(required, props, name)


class ToolStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.settings = FakeCtx({"send_enabled": True})
        self.handlers = tools.make_handlers(lambda: self.data_dir, self.settings.get_config)

    def tearDown(self):
        self.tmp.cleanup()

    def _call_all(self, names):
        out = {}
        with mock.patch.object(socket.socket, "connect", _no_network), \
             mock.patch.object(subprocess, "Popen", _no_spawn):
            for name in names:
                out[name] = json.loads(self.handlers[name](ARGS[name]))
        return out

    def _write_setup(self, python, venv_python):
        (self.data_dir / client.SETUP_FILE).write_text(
            json.dumps({"python": python, "venv_python": str(venv_python)}), encoding="utf-8"
        )

    def _current_python(self):
        return f"{sys.version_info[0]}.{sys.version_info[1]}"

    def test_without_setup_every_tool_says_not_set_up(self):
        for name, result in self._call_all(["max_me", "max_chats", "max_history", "max_status"]).items():
            self.assertEqual(result["status"], "not_set_up", name)
            self.assertIn("hermes max-messenger setup", result["hint"], name)

    def test_half_written_setup_file_is_not_set_up_not_a_crash(self):
        (self.data_dir / client.SETUP_FILE).write_text('{"python": "3.1', encoding="utf-8")
        self.assertEqual(self._call_all(["max_me"])["max_me"]["status"], "not_set_up")

    def test_setup_by_another_python_is_stale(self):
        venv_python = self.data_dir / "venv-python"
        venv_python.write_text("", encoding="utf-8")
        self._write_setup("2.7", venv_python)
        self.assertEqual(self._call_all(["max_me"])["max_me"]["status"], "setup_stale")

    def test_setup_whose_venv_is_gone_is_stale(self):
        self._write_setup(self._current_python(), self.data_dir / "missing" / "python")
        self.assertEqual(self._call_all(["max_me"])["max_me"]["status"], "setup_stale")

    def test_set_up_but_sidecar_not_running_is_sidecar_down_and_nothing_starts_it(self):
        venv_python = self.data_dir / "venv-python"
        venv_python.write_text("", encoding="utf-8")
        self._write_setup(self._current_python(), venv_python)
        for name, result in self._call_all(["max_me", "max_chats", "max_history", "max_status"]).items():
            self.assertEqual(result["status"], "sidecar_down", name)
            self.assertIn("hermes max-messenger start", result["hint"], name)
        self.assertFalse((self.data_dir / client.SOCKET_NAME).exists())

    def test_deleted_profile_is_reported_not_raised(self):
        def gone():
            raise FileNotFoundError("profile renamed")
        handlers = tools.make_handlers(gone, self.settings.get_config)
        self.assertEqual(json.loads(handlers["max_me"]({}))["status"], "profile_unavailable")


class NoSendTest(unittest.TestCase):
    def test_confirm_hook_blocks_whatever_the_settings(self):
        verdict = hooks.pre_tool_call(tool_name="max_send_confirm", args={"draft_id": "d"}, task_id="t")
        self.assertEqual(verdict["action"], "block")

    def test_hook_ignores_other_tools(self):
        for name in ("terminal", "max_me", "max_send_draft", "send_message"):
            self.assertIsNone(hooks.pre_tool_call(tool_name=name, args={}, task_id="t"), name)

    def test_send_tools_refuse_while_send_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            handlers = tools.make_handlers(lambda: Path(tmp), FakeCtx({}).get_config)
            for name in ("max_send_draft", "max_send_confirm"):
                self.assertEqual(json.loads(handlers[name](ARGS[name]))["status"], "send_disabled", name)

    def test_send_tools_refuse_in_this_version_even_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            handlers = tools.make_handlers(lambda: Path(tmp), FakeCtx({"send_enabled": True}).get_config)
            for name in ("max_send_draft", "max_send_confirm"):
                result = json.loads(handlers[name](ARGS[name]))
                self.assertEqual(result["status"], "send_unavailable", name)


class CliTest(unittest.TestCase):
    def _run(self, argv, data_dir):
        import argparse
        parser = argparse.ArgumentParser(prog="hermes max-messenger")
        cli.setup_argparse(parser)
        args = parser.parse_args(argv)
        with mock.patch("sys.stdout") as out:
            code = cli.handle(args, lambda: data_dir)
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        return code, printed

    def test_status_reports_not_set_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, printed = self._run(["status"], Path(tmp))
        self.assertEqual(code, 0)
        self.assertIn("not_set_up", printed)

    def test_unbuilt_commands_fail_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            for sub in ("setup", "login", "logout", "start", "stop", "reconnect"):
                code, printed = self._run([sub], Path(tmp))
                self.assertNotEqual(code, 0, sub)
                self.assertIn("not available", printed, sub)


if __name__ == "__main__":
    unittest.main()
