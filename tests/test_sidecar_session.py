"""Requirements for the MAX connection held by the sidecar (plan step 4).

What a user relies on:
- the sidecar only ever restores the session made by `hermes max-messenger login` in a terminal;
  with no session, a revoked one or another account it stops at `auth_required` and does not
  knock on MAX again and again (each attempt is a chance for MAX to flag the number);
- a dropped connection comes back on its own with growing pauses, up to a ceiling; after that it is
  `disconnected`, said once, and tried every ten minutes for as long as the network is away; a person
  who asks to reconnect does not wait for the next attempt;
- every new connection is a new generation, and a late "connection lost" from an old one does not
  tear down the current one.

MAX itself is replaced by a fake adapter with the contract of `sidecar/max_adapter.py`.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path

from _helpers import sidecar_module

session = sidecar_module("session")
journal = sidecar_module("journal")
read = sidecar_module("read")
send = sidecar_module("send")
contract = sidecar_module("contract")

ACCOUNT = 1001
OTHER = 2002


class FakeMax:
    """MAX as the sidecar sees it: each connect attempt takes the next scripted outcome."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.adapters = []

    @property
    def connects(self):
        return sum(a.connect_calls for a in self.adapters)

    def factory(self, *, on_message, on_disconnect, on_change=None):
        adapter = FakeAdapter(self, on_message, on_disconnect)
        adapter.on_change = on_change
        self.adapters.append(adapter)
        return adapter


class FakeAdapter:
    def __init__(self, server, on_message, on_disconnect):
        self.server, self.on_message, self.on_disconnect = server, on_message, on_disconnect
        self.connect_calls = 0
        self.closed = False
        self.account = None

    async def connect(self):
        self.connect_calls += 1
        outcome = self.server.outcomes.pop(0) if self.server.outcomes else "ok"
        if outcome == "auth":
            raise contract.AuthRequired()
        if outcome == "network":
            raise ConnectionError("network is unreachable")
        self.account = OTHER if outcome == "other_account" else ACCOUNT

    def me(self):
        return {"id": self.account, "name": "Test Account"}

    async def close(self):
        self.closed = True

    async def drop(self):
        """The server closed the socket: the adapter reports it the way the contract says."""
        await self.on_disconnect()


class SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session_file = Path(self.tmp.name) / "session.db"
        self.session_file.write_bytes(b"saved session")
        self.delays = []
        self.hold = None  # an Event: a slow pause lasts until it is set

    def tearDown(self):
        self.tmp.cleanup()

    async def _sleep(self, seconds):
        self.delays.append(seconds)
        if seconds >= 600 and self.hold is not None:
            await self.hold.wait()

    def conn(self, server, **kwargs):
        options = {"base_delay": 1.0, "max_delay": 4.0, "max_attempts": 5, **kwargs}
        return session.Connection(server.factory, session_file=self.session_file,
                                  expected_account_id=ACCOUNT, sleep=self._sleep, **options)

    async def test_a_saved_session_of_the_expected_account_becomes_ready(self):
        server = FakeMax("ok")
        c = self.conn(server)
        await c.start()
        status = c.status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["generation"], 1)
        self.assertEqual(status["account_id"], ACCOUNT)
        self.assertEqual(server.connects, 1)

    async def test_edits_and_deletions_of_max_reach_the_handler_given_to_the_connection(self):
        server, changes = FakeMax("ok"), []
        c = self.conn(server, on_change=changes.append)
        await c.start()
        server.adapters[0].on_change({"kind": "delete", "chat_id": 1, "message_ids": [2], "ttl": False})
        self.assertEqual(changes, [{"kind": "delete", "chat_id": 1, "message_ids": [2], "ttl": False}])

    async def test_without_a_session_file_it_never_contacts_max(self):
        self.session_file.unlink()
        server = FakeMax()
        c = self.conn(server)
        await c.start()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertEqual(server.adapters, [], "no adapter, no network")

    async def test_a_revoked_session_stops_at_auth_required_after_one_attempt(self):
        server = FakeMax("auth", "ok")
        c = self.conn(server)
        await c.start()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertEqual(server.connects, 1)
        self.assertEqual(self.delays, [])

    async def test_another_account_is_auth_required_and_its_connection_is_closed(self):
        server = FakeMax("other_account")
        c = self.conn(server)
        await c.start()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertTrue(server.adapters[0].closed)
        self.assertEqual(server.connects, 1)

    async def test_a_dropped_connection_comes_back_with_growing_pauses(self):
        server = FakeMax("ok", "network", "network", "ok")
        c = self.conn(server)
        await c.start()
        await server.adapters[0].drop()
        self.assertEqual(c.status()["state"], "ready")
        self.assertEqual(c.status()["generation"], 2)
        self.assertEqual(self.delays, [1.0, 2.0, 4.0])
        self.assertTrue(server.adapters[0].closed, "the old connection is closed before a new one")

    async def test_while_the_old_connection_closes_the_tools_say_that_it_is_reconnecting(self):
        # Closing a broken connection takes up to 10 s; "ready" with a refusal tells the agent nothing.
        server, closing = FakeMax("ok", "ok"), asyncio.Event()
        c = self.conn(server)
        await c.start()
        server.adapters[0].close = closing.wait
        lost = asyncio.ensure_future(server.adapters[0].drop())
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(server.connects, 1, "the old connection is still closing")
        self.assertEqual(c.status()["state"], "reconnecting")
        sender = send.Sender(c, journal.Journal(Path(self.tmp.name) / "journal.jsonl"))
        draft = await sender.prepare({"session_key": "s", "chat_id": 11, "text": "привет"})
        for answer in (await read.Reader(c).me({}), draft):
            self.assertEqual((answer["ok"], answer["status"]), (False, "reconnecting"))
            self.assertIn("reconnecting to MAX", answer["hint"])
        self.assertIn("nothing was sent", draft["hint"])
        closing.set()
        await asyncio.wait_for(lost, 5)
        self.assertEqual((c.status()["state"], c.status()["generation"]), ("ready", 2))

    async def test_every_new_connection_tells_the_bridge_to_catch_up_and_a_refused_one_does_not(self):
        # The bridge posts what came while the sidecar was not connected (plan step 9).
        server = FakeMax("ok", "network", "ok")
        ready = []

        async def on_ready():
            ready.append(c.status()["generation"])

        c = self.conn(server, on_ready=on_ready)
        await c.start()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(ready, [1])
        await server.adapters[0].drop()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(ready, [1, 2])
        refused = self.conn(FakeMax("auth"), on_ready=on_ready)
        await refused.start()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(ready, [1, 2])

    async def until(self, true):
        for _ in range(200):
            if true():
                return
            await asyncio.sleep(0)
        self.fail("it did not happen")

    async def test_a_network_away_for_hours_is_tried_every_ten_minutes_until_it_is_back(self):
        server = FakeMax("ok", *["network"] * (5 + 30))
        c = self.conn(server)
        await c.start()
        await server.adapters[0].drop()
        self.assertEqual(c.status()["state"], "ready")
        self.assertEqual(c.status()["generation"], 2)
        self.assertEqual(self.delays[:5], [1.0, 2.0, 4.0, 4.0, 4.0], "pauses grow and stop at the ceiling")
        self.assertEqual(self.delays[5:], [600.0] * 31, "then rare attempts, however many it takes")

    async def test_a_person_who_asks_to_reconnect_does_not_wait_for_the_next_attempt(self):
        self.hold = asyncio.Event()
        server = FakeMax("ok", *["network"] * 5, "network", "ok")
        c = self.conn(server)
        await c.start()
        lost = asyncio.ensure_future(server.adapters[0].drop())
        await self.until(lambda: c.status()["state"] == "disconnected")
        self.assertEqual(server.connects, 1 + 5)
        await c.reconnect()  # `hermes max-messenger reconnect`
        self.assertEqual(c.status()["state"], "reconnecting", "what the command prints")
        await asyncio.wait_for(lost, 5)
        self.assertEqual(c.status()["state"], "ready")
        self.assertEqual(self.delays[-1], 1.0, "quick attempts again: the first at once, the second after a second")

    async def test_a_session_revoked_during_the_rare_attempts_stops_them(self):
        server = FakeMax("ok", *["network"] * 7, "auth", "ok")
        c = self.conn(server)
        await c.start()
        await server.adapters[0].drop()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertEqual(server.connects, 1 + 8)

    async def test_max_gone_for_long_is_told_to_the_bridge(self):
        self.hold = asyncio.Event()
        server = FakeMax("ok", *["network"] * 5)
        states = []

        async def on_down():
            states.append(c.status()["state"])
        c = self.conn(server, on_down=on_down)
        await c.start()
        lost = asyncio.ensure_future(server.adapters[0].drop())
        await self.until(lambda: states)
        self.assertEqual(states, ["disconnected"], "not a word during the quick attempts")
        self.hold.set()
        await lost

    async def test_a_missing_sign_in_is_told_to_the_bridge(self):
        self.session_file.unlink()
        states = []

        async def on_down():
            states.append(c.status()["state"])
        c = self.conn(FakeMax(), on_down=on_down)
        await c.start()
        await self.until(lambda: states)
        self.assertEqual(states, ["auth_required"])

    async def test_a_session_revoked_while_reconnecting_stops_the_loop(self):
        server = FakeMax("ok", "network", "auth", "ok")
        c = self.conn(server)
        await c.start()
        await server.adapters[0].drop()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertEqual(server.connects, 3)
        self.assertEqual(self.delays, [1.0, 2.0])

    async def test_reconnect_does_not_bypass_auth_required(self):
        server = FakeMax("auth", "ok")
        c = self.conn(server)
        await c.start()
        await c.reconnect()
        self.assertEqual(c.status()["state"], "auth_required")
        self.assertEqual(server.connects, 1, "only `login` in a terminal can fix auth_required")

    async def test_a_late_disconnect_of_an_old_connection_is_ignored(self):
        server = FakeMax("ok", "ok")
        c = self.conn(server)
        await c.start()
        old = server.adapters[0]
        await old.drop()
        self.assertEqual(c.status()["generation"], 2)
        await old.drop()  # the old socket reports its end once more
        self.assertEqual(c.status()["state"], "ready")
        self.assertEqual(c.status()["generation"], 2)
        self.assertEqual(server.connects, 2)

    async def test_status_carries_no_secrets_or_names(self):
        server = FakeMax("ok")
        c = self.conn(server)
        await c.start()
        self.assertLessEqual(set(c.status()), {"state", "generation", "account_id", "since"})


if __name__ == "__main__":
    unittest.main()
