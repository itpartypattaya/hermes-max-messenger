"""Requirements for `hermes max-messenger setup|login|logout|start|stop|status|reconnect` (plan step 5).

What a user relies on:
- `setup` downloads only with the person's consent, only from PyPI, only the hash-pinned wheels of
  the lock file, and ignores local pip configuration; a failed or interrupted setup leaves
  "not set up", never a half-built venv that looks ready;
- `login` and `logout` happen only in a person's terminal and never while the sidecar runs;
- after `start` the sidecar runs on its own (it outlives the command) and every Hermes process sees
  it without a Hermes restart; `stop` stops it and removes its socket; starting twice is harmless;
- `status` and `reconnect` say what state the sidecar is in and what to do next.
"""
import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, ROOT, plugin_module

cli = plugin_module("cli")
client = plugin_module("client")


def run_cli(argv, data_dir, **kwargs):
    parser = argparse.ArgumentParser(prog="hermes max-messenger")
    cli.setup_argparse(parser)
    args = parser.parse_args(argv)
    out = io.StringIO()
    with mock.patch("sys.stdout", out):
        code = cli.handle(args, lambda: data_dir, **kwargs)
    return code, out.getvalue()


def _no_spawn(*args, **kwargs):
    raise AssertionError("nothing may be started here")


def write_setup(data_dir, venv_python):
    (data_dir / client.SETUP_FILE).write_text(
        json.dumps({"python": client.current_python(), "venv_python": str(venv_python)}), encoding="utf-8")


class FakePip:
    """Stands in for `python -m venv` and `pip install`: the network is not part of a unit test."""

    def __init__(self, pip_code=0):
        self.pip_code = pip_code
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[1:3] == ["-m", "venv"]:
            venv = Path(argv[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0)
        return subprocess.CompletedProcess(argv, self.pip_code)


class CommandsWithoutProcessesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin-data"
        self.data_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_without_setup_says_not_set_up(self):
        code, printed = run_cli(["status"], self.data_dir)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(printed)["setup"], "not_set_up")

    def test_start_without_setup_refuses_and_starts_nothing(self):
        with mock.patch.object(subprocess, "Popen", _no_spawn):
            code, printed = run_cli(["start"], self.data_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("hermes max-messenger setup", printed)

    def test_setup_without_consent_downloads_nothing(self):
        pip = FakePip()
        code, printed = run_cli(["setup"], self.data_dir, run=pip, isatty=lambda: False)
        self.assertNotEqual(code, 0)
        self.assertIn("--yes", printed)
        self.assertEqual(pip.calls, [])
        self.assertFalse((self.data_dir / "venv").exists())

    def test_a_person_can_decline_setup_at_the_prompt(self):
        pip = FakePip()
        code, _ = run_cli(["setup"], self.data_dir, run=pip, isatty=lambda: True, ask=lambda prompt: "n")
        self.assertNotEqual(code, 0)
        self.assertEqual(pip.calls, [])

    def test_setup_installs_only_hash_pinned_wheels_from_pypi(self):
        pip = FakePip()
        with mock.patch.dict(os.environ, {"PIP_INDEX_URL": "https://mirror.invalid/simple",
                                          "PIP_CONFIG_FILE": "/tmp/evil.conf"}):
            code, _ = run_cli(["setup", "--yes"], self.data_dir, run=pip, isatty=lambda: False)
        self.assertEqual(code, 0)
        venv_call, pip_call = pip.calls
        self.assertEqual(venv_call[0][:3], [sys.executable, "-m", "venv"],
                         "the venv is built by the interpreter Hermes runs on")
        argv, kwargs = pip_call
        self.assertEqual(argv[1:4], ["-m", "pip", "install"])
        for flag in ("--require-hashes", "--no-deps", "--isolated", "--no-input"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--only-binary") + 1], ":all:")
        self.assertEqual(argv[argv.index("--index-url") + 1], "https://pypi.org/simple")
        self.assertEqual(Path(argv[argv.index("-r") + 1]), ROOT / "sidecar" / "requirements.lock")
        self.assertFalse([k for k in kwargs["env"] if k.startswith("PIP_")], "local pip config is ignored")
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        record = json.loads((self.data_dir / client.SETUP_FILE).read_text(encoding="utf-8"))
        self.assertEqual(record["python"], client.current_python())
        self.assertEqual(client.probe(self.data_dir)["status"], "sidecar_down", "set up, not started")

    def test_a_failed_setup_leaves_not_set_up_even_over_a_good_one(self):
        run_cli(["setup", "--yes"], self.data_dir, run=FakePip(), isatty=lambda: False)
        self.assertEqual(client.probe(self.data_dir)["status"], "sidecar_down")
        code, printed = run_cli(["setup", "--yes"], self.data_dir, run=FakePip(pip_code=1), isatty=lambda: False)
        self.assertNotEqual(code, 0)
        self.assertEqual(client.probe(self.data_dir)["status"], "not_set_up")
        self.assertIn("setup", printed)

    def test_login_needs_a_persons_terminal(self):
        write_setup(self.data_dir, sys.executable)
        with mock.patch.object(subprocess, "run", _no_spawn):
            code, printed = run_cli(["login"], self.data_dir, isatty=lambda: False)
        self.assertNotEqual(code, 0)
        self.assertIn("terminal", printed)

    def test_logout_without_consent_does_nothing(self):
        write_setup(self.data_dir, sys.executable)
        with mock.patch.object(subprocess, "run", _no_spawn):
            code, printed = run_cli(["logout"], self.data_dir, isatty=lambda: False)
        self.assertNotEqual(code, 0)
        self.assertIn("--yes", printed)


@unittest.skipUnless(POSIX, "the sidecar runs on linux and macos")
class SidecarProcessTest(unittest.TestCase):
    """The real sidecar entry point, started by the real `start`. No session: MAX is never contacted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin-data"
        self.data_dir.mkdir()
        write_setup(self.data_dir, sys.executable)  # the test interpreter stands in for the venv

    def tearDown(self):
        resp = client.call(self.data_dir, "ping", {}, timeout=1)
        if resp.get("status") == "pong":
            os.kill(resp["pid"], 9)
        self.tmp.cleanup()

    def sidecar_state(self):
        return client.call(self.data_dir, "status", {}, timeout=2)

    def test_start_runs_a_sidecar_that_outlives_the_command_and_stop_ends_it(self):
        code, printed = run_cli(["start"], self.data_dir)
        self.assertIn("auth_required", printed, "running, but nobody has signed in")
        self.assertIn("hermes max-messenger login", printed)
        state = self.sidecar_state()
        self.assertEqual(state["status"], "auth_required")
        self.assertNotEqual(state["pid"], os.getpid())
        self.assertNotEqual(os.getpgid(state["pid"]), os.getpgid(0),
                            "its own session: closing the terminal of `start` does not kill it")
        self.assertEqual(json.loads(run_cli(["status"], self.data_dir)[1])["sidecar"]["state"], "auth_required")

        code, printed = run_cli(["start"], self.data_dir)
        self.assertEqual(code, 0)
        self.assertIn("already running", printed)
        self.assertEqual(self.sidecar_state()["pid"], state["pid"])

        code, printed = run_cli(["stop"], self.data_dir)
        self.assertEqual(code, 0)
        self.assertEqual(self.sidecar_state()["status"], "sidecar_down")
        self.assertFalse((self.data_dir / client.SOCKET_NAME).exists())
        self.assertEqual(run_cli(["stop"], self.data_dir)[0], 0, "stopping a stopped sidecar is harmless")

    def test_the_sidecar_log_is_the_owners_only(self):
        run_cli(["start"], self.data_dir)
        self.assertEqual((self.data_dir / "sidecar.log").stat().st_mode & 0o777, 0o600)

    def test_reconnect_does_not_fix_a_missing_login(self):
        run_cli(["start"], self.data_dir)
        code, printed = run_cli(["reconnect"], self.data_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("auth_required", printed)
        self.assertIn("hermes max-messenger login", printed)

    def test_setup_login_and_logout_refuse_while_the_sidecar_runs(self):
        run_cli(["start"], self.data_dir)
        pid = self.sidecar_state()["pid"]
        with mock.patch.object(subprocess, "run", _no_spawn):
            for argv in (["setup", "--yes"], ["login"], ["logout", "--yes"]):
                code, printed = run_cli(argv, self.data_dir, isatty=lambda: True)
                self.assertNotEqual(code, 0, argv)
                self.assertIn("hermes max-messenger stop", printed, argv)
        self.assertEqual(self.sidecar_state()["pid"], pid)
        self.assertTrue(Path(json.loads((self.data_dir / client.SETUP_FILE).read_text())["venv_python"]).exists())

    def test_a_sidecar_that_dies_at_start_is_reported_with_its_log(self):
        write_setup(self.data_dir, Path(self.tmp.name) / "python-that-fails")
        broken = Path(self.tmp.name) / "python-that-fails"
        broken.write_text("#!/bin/sh\necho 'boom' >&2\nexit 3\n", encoding="utf-8")
        broken.chmod(0o755)
        t0 = time.monotonic()
        code, printed = run_cli(["start"], self.data_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("sidecar.log", printed)
        self.assertLess(time.monotonic() - t0, 10)


if __name__ == "__main__":
    unittest.main()
