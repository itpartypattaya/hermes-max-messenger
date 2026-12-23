"""Requirements for the unix socket between Hermes and the sidecar (plan step 4).

What a user relies on:
- every Hermes process (gateway, CLI, dashboard) reaches the one sidecar through one socket that
  only its owner can open;
- a tool never hangs on the sidecar: a dead, stale or silent sidecar is a clear answer within the
  tool's own deadline, and the rest of Hermes keeps working;
- the plugin refuses a socket that belongs to another user (it could be a fake sidecar);
- oversize input is refused and the sidecar keeps serving.
"""
import asyncio
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers import POSIX, plugin_module, sidecar_module

protocol = sidecar_module("protocol")
ipc = sidecar_module("ipc")
client = plugin_module("client")


class Calls:
    def __init__(self):
        self.ops = []

    async def echo(self, args):
        self.ops.append("echo")
        return {"status": "echoed", "value": args.get("value")}


class RunningServer:
    """The real IPC server of the sidecar on its own event loop thread."""

    def __init__(self, data_dir, handlers):
        self.path = Path(data_dir) / client.SOCKET_NAME
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        dispatcher = protocol.Dispatcher(handlers)
        self.server = asyncio.run_coroutine_threadsafe(ipc.serve(self.path, dispatcher), self.loop).result(5)

    def stop(self):
        async def close():
            self.server.close()
            await self.server.wait_closed()
        asyncio.run_coroutine_threadsafe(close(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@unittest.skipUnless(POSIX, "unix sockets: the plugin declares platforms [linux, macos]")
class IpcTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.calls = Calls()

    def tearDown(self):
        self.tmp.cleanup()

    def serve(self):
        server = RunningServer(self.data_dir, {"echo": self.calls.echo})
        self.addCleanup(server.stop)
        return server

    def test_a_sidecar_that_does_not_know_an_operation_is_one_of_another_version(self):
        # the plugin was updated, the sidecar runs on: the person hears "restart it", not a code
        self.serve()
        resp = client.call(self.data_dir, "operation_of_a_newer_plugin", {}, timeout=5)
        self.assertIs(resp["ok"], False)
        self.assertEqual(resp["status"], "sidecar_incompatible")
        self.assertIn("hermes max-messenger stop", resp["hint"])

    def test_a_call_reaches_the_sidecar_and_comes_back(self):
        self.serve()
        resp = client.call(self.data_dir, "echo", {"value": "Привет 😀"}, timeout=5)
        self.assertIs(resp["ok"], True)
        self.assertEqual(resp["status"], "echoed")
        self.assertEqual(resp["value"], "Привет 😀")

    def test_the_socket_is_open_to_its_owner_only(self):
        server = self.serve()
        self.assertEqual(server.path.stat().st_mode & 0o777, 0o600)

    def test_no_sidecar_is_sidecar_down_at_once(self):
        t0 = time.monotonic()
        self.assertEqual(client.call(self.data_dir, "echo", {}, timeout=5)["status"], "sidecar_down")
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_a_stale_socket_after_kill_is_sidecar_down(self):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(self.data_dir / client.SOCKET_NAME))
        stale.close()  # the file stays, nobody listens: what `kill -9` leaves behind
        self.assertEqual(client.call(self.data_dir, "echo", {}, timeout=5)["status"], "sidecar_down")

    def test_a_silent_sidecar_is_a_timeout_within_the_deadline(self):
        path = self.data_dir / client.SOCKET_NAME
        silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        silent.bind(str(path))
        os.chmod(path, 0o600)
        silent.listen(1)
        self.addCleanup(silent.close)
        t0 = time.monotonic()
        resp = client.call(self.data_dir, "echo", {}, timeout=0.5)
        elapsed = time.monotonic() - t0
        self.assertEqual(resp["status"], "sidecar_timeout")
        self.assertLess(elapsed, 1.0)

    def test_a_socket_of_another_user_is_refused_before_anything_is_sent(self):
        self.serve()
        with mock.patch.object(client.os, "getuid", return_value=os.getuid() + 1):
            resp = client.call(self.data_dir, "echo", {"value": 1}, timeout=5)
        self.assertEqual(resp["status"], "socket_not_owned")
        self.assertEqual(self.calls.ops, [])

    def test_an_oversize_request_is_refused_and_the_sidecar_keeps_serving(self):
        self.serve()
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(5)
        raw.connect(str(self.data_dir / client.SOCKET_NAME))
        raw.sendall(b'{"x": "' + b"a" * (protocol.MAX_LINE + 10) + b'"}\n')
        answer = b""
        while not answer.endswith(b"\n"):
            chunk = raw.recv(4096)
            if not chunk:
                break
            answer += chunk
        raw.close()
        self.assertEqual(protocol.decode(answer)["status"], "bad_request")
        self.assertEqual(self.calls.ops, [])
        self.assertEqual(client.call(self.data_dir, "echo", {}, timeout=5)["status"], "echoed")

    def test_a_sidecar_of_another_version_is_reported_as_incompatible(self):
        self.serve()
        # The plugin and the sidecar load the same protocol file as two modules; a newer plugin
        # is the plugin's copy with a bumped version.
        self.assertIsNot(client.protocol, protocol)
        with mock.patch.object(client.protocol, "PROTO", protocol.PROTO + 1):
            resp = client.call(self.data_dir, "echo", {}, timeout=5)
        self.assertEqual(resp["status"], "sidecar_incompatible")
        self.assertEqual(self.calls.ops, [])

    def test_two_hermes_processes_are_served_side_by_side(self):
        self.serve()
        results = []

        def worker(n):
            results.append(client.call(self.data_dir, "echo", {"value": n}, timeout=5)["value"])

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(sorted(results), [0, 1, 2, 3, 4])

    def test_a_profile_path_too_long_for_a_unix_socket_is_a_clear_error(self):
        deep = self.data_dir / ("p" * 60) / ("q" * 60)
        deep.mkdir(parents=True)
        self.assertEqual(client.call(deep, "echo", {}, timeout=5)["status"], "socket_path_too_long")
        with self.assertRaises(ipc.SocketPathTooLong):
            asyncio.run(ipc.serve(deep / client.SOCKET_NAME, protocol.Dispatcher({})))


if __name__ == "__main__":
    unittest.main()
