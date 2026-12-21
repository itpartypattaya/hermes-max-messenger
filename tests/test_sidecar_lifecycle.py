"""Requirements for "one sidecar per Hermes profile" (plan step 4). Real processes, real signals.

What a user relies on:
- however many times the sidecar is started (systemd, a person, two at once), exactly one holds the
  MAX connection; the others see it running and leave without touching the socket;
- after `kill -9` or a power cut the next start comes up: the leftover socket is removed under the
  lock, so it is never removed from under a live sidecar;
- a start that finds the lock held by a sidecar that never became ready gives up within its
  deadline instead of hanging a systemd unit or a terminal;
- a clean stop removes the socket; the data dir is the owner's only;
- `stop` says "stopped" only when `login`, `logout` and `start` can go on, also when MAX closes slowly.
"""
import io
import json
import os
import signal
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
STUB = ROOT / "tests" / "_sidecar_stub.py"


@unittest.skipUnless(POSIX, "flock and unix sockets: the plugin declares platforms [linux, macos]")
class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin-data"
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(5)
            for stream in (proc.stdout, proc.stderr):
                stream.close()
        self.tmp.cleanup()

    def start(self, ready_timeout=5.0, close_seconds=0.0):
        proc = subprocess.Popen([sys.executable, str(STUB), str(self.data_dir), str(ready_timeout), str(close_seconds)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.procs.append(proc)
        return proc

    def ping(self, timeout=10.0):
        """Wait for a sidecar to answer; returns the pid that answered."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = client.call(self.data_dir, "ping", {}, timeout=1)
            if resp.get("status") == "pong":
                return resp["pid"]
            time.sleep(0.05)
        self.fail("no sidecar answered ping")

    def result_of(self, proc, timeout=10.0):
        out, err = proc.communicate(timeout=timeout)
        lines = out.decode().strip().splitlines()
        if not lines:
            self.fail(f"the sidecar printed no result (exit {proc.returncode}): {err.decode()[-600:]}")
        return json.loads(lines[-1])["result"]

    def test_two_starts_at_once_give_exactly_one_owner(self):
        a, b = self.start(), self.start()
        owner_pid = self.ping()
        loser = b if owner_pid == a.pid else a
        owner = a if loser is b else b
        self.assertEqual(owner.pid, owner_pid)
        self.assertEqual(self.result_of(loser), "already_running")
        self.assertEqual(loser.returncode, 0)
        self.assertIsNone(owner.poll(), "the owner keeps running")
        self.assertEqual(self.ping(), owner_pid, "the loser did not take the socket over")

    def test_a_start_after_kill_9_comes_up_through_the_leftover_socket(self):
        first = self.start()
        self.ping()
        first.send_signal(signal.SIGKILL)
        first.wait(5)
        socket_path = self.data_dir / client.SOCKET_NAME
        self.assertTrue(socket_path.exists(), "kill -9 leaves the socket file behind")
        self.assertEqual(client.call(self.data_dir, "ping", {}, timeout=1)["status"], "sidecar_down")
        second = self.start()
        self.assertEqual(self.ping(), second.pid)

    def test_a_held_lock_without_a_ready_sidecar_gives_up_within_the_deadline(self):
        import fcntl
        self.data_dir.mkdir(mode=0o700)
        holder = open(self.data_dir / "sidecar.lock", "w")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)  # a sidecar stuck before opening its socket
        t0 = time.monotonic()
        proc = self.start(ready_timeout=1.0)
        self.assertEqual(self.result_of(proc), "lock_timeout")
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertNotEqual(proc.returncode, 0, "systemd must see the failed start")
        self.assertFalse((self.data_dir / client.SOCKET_NAME).exists())

    def test_a_clean_stop_removes_the_socket(self):
        proc = self.start()
        self.ping()
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.result_of(proc), "stopped")
        self.assertEqual(proc.returncode, 0)
        self.assertFalse((self.data_dir / client.SOCKET_NAME).exists())
        self.assertEqual(client.call(self.data_dir, "ping", {}, timeout=1)["status"], "sidecar_down")

    def test_stop_waits_for_a_slow_close_so_login_can_follow_at_once(self):
        from sidecar import lifecycle
        self.start(close_seconds=1.5)
        self.ping()
        with mock.patch("sys.stdout", io.StringIO()) as out:
            code = cli._stop(self.data_dir)
        self.assertEqual((code, out.getvalue().strip()), (0, "The sidecar is stopped."))
        with lifecycle.hold_lock(self.data_dir):  # what `login` and `logout` take first; Busy → `sidecar_running`
            pass

    def test_the_data_dir_and_socket_are_the_owners_only(self):
        self.start()
        self.ping()
        self.assertEqual(self.data_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.data_dir / client.SOCKET_NAME).stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
