"""The MAX connection held by the sidecar: restore-only, its own reconnect, generations.

States: `starting` → `ready` | `auth_required` | `disconnected`; `reconnecting` between attempts.
- No session file, a session MAX refused, or another account → `auth_required`. The sidecar does
  not knock again: each attempt is a chance for MAX to flag the number. Only
  `hermes max-messenger login` in a terminal fixes it, then the sidecar is started again.
- A dropped connection is retried with pauses `base_delay * 2**n` up to `max_delay`; after
  `max_attempts` failed attempts it is `disconnected` and tried once every `slow_delay` seconds for as
  long as it takes (a router or MAX may be down for hours). `reconnect()` (a person asked) starts the
  quick attempts again at once.
- Each successful connection is a new `generation`. The disconnect callback of an adapter is bound
  to that adapter: a late "connection lost" from an old one does not touch the current one.
- `on_ready()` runs in its own task after each successful connection (the bridge catches up there),
  `on_down()` when the state becomes `disconnected` or `auth_required` and after each slow attempt that
  failed (the bridge tells the person, once).
"""
import asyncio
import logging
import time
from pathlib import Path

from .contract import AuthRequired

log = logging.getLogger("max_messenger.sidecar.session")


class Connection:
    def __init__(self, adapter_factory, *, session_file, expected_account_id, on_message=None,
                 on_change=None, on_ready=None, on_down=None, sleep=asyncio.sleep, clock=time.time, base_delay=1.0,
                 max_delay=60.0, max_attempts=8, slow_delay=600.0):
        self._factory = adapter_factory
        self._session_file = Path(session_file)
        self._expected = expected_account_id
        self._on_message = on_message
        self._on_change = on_change
        self._on_ready, self._on_down = on_ready, on_down
        self._background = set()
        self._sleep = sleep
        self._clock = clock
        self._base_delay, self._max_delay, self._max_attempts = base_delay, max_delay, max_attempts
        self._slow_delay = slow_delay
        self._asked = asyncio.Event()  # a person asked to reconnect during a slow pause
        self._state = "starting"
        self._since = clock()
        self._generation = 0
        self._adapter = None
        self._account_id = None
        self._busy = False

    @property
    def adapter(self):
        """The live adapter, or None when not `ready`."""
        return self._adapter if self._state == "ready" else None

    @property
    def generation(self) -> int:
        return self._generation

    def status(self) -> dict:
        return {"state": self._state, "generation": self._generation,
                "account_id": self._account_id, "since": self._since}

    def _set(self, state):
        if state != self._state:
            self._state, self._since = state, self._clock()
            log.info("state %s generation %d", state, self._generation)

    def _settle(self, state):
        self._set(state)
        callback = self._on_ready if state == "ready" else self._on_down
        if callback is not None:
            task = asyncio.get_running_loop().create_task(callback())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def start(self):
        if self._expected is None or not self._session_file.exists():
            self._settle("auth_required")
            return
        await self._connect_cycle(first_delay=False)

    async def reconnect(self):
        """A person asked (`hermes max-messenger reconnect`). Never fixes `auth_required`."""
        if self._state != "disconnected":
            return
        if self._busy:  # between slow attempts: go on at once
            self._set("reconnecting")
            self._asked.set()
            return
        await self._connect_cycle(first_delay=False)

    async def close(self):
        old, self._adapter = self._adapter, None
        self._set("disconnected")
        await self._close_adapter(old)

    async def _lost(self, adapter):
        if adapter is not self._adapter or self._state != "ready" or self._busy:
            return  # a late report from an old connection
        self._adapter = None
        self._set("reconnecting")  # before the close, which may take 10 s: a refusal must not say "ready"
        await self._close_adapter(adapter)
        await self._connect_cycle(first_delay=True)

    async def _connect_cycle(self, *, first_delay):
        self._busy = True
        self._asked.clear()
        try:
            while True:
                self._set("starting" if self._generation == 0 else "reconnecting")
                outcome = await self._quick_attempts(first_delay)
                asked = False
                while outcome == "failed" and not asked:
                    self._settle("disconnected")
                    asked = await self._slow_pause()
                    if not asked:
                        outcome = await self._attempt()
                if outcome != "failed":
                    self._settle(outcome)
                    return
                first_delay = False
        finally:
            self._busy = False

    async def _quick_attempts(self, first_delay) -> str:
        attempts = self._max_attempts if first_delay else self._max_attempts + 1
        for n in range(attempts):
            wait_index = n if first_delay else n - 1
            if wait_index >= 0:
                await self._sleep(min(self._base_delay * 2 ** wait_index, self._max_delay))
            outcome = await self._attempt()
            if outcome != "failed":
                return outcome
        return "failed"

    async def _slow_pause(self) -> bool:
        """Wait for the next slow attempt; True when a person asked to reconnect meanwhile."""
        nap = asyncio.ensure_future(self._sleep(self._slow_delay))
        asked = asyncio.ensure_future(self._asked.wait())
        try:
            await asyncio.wait({nap, asked}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            nap.cancel()
            asked.cancel()
        if not self._asked.is_set():
            return False
        self._asked.clear()
        return True

    async def _attempt(self) -> str:
        adapter = None

        async def on_disconnect():
            await self._lost(adapter)

        adapter = self._factory(on_message=self._on_message, on_change=self._on_change, on_disconnect=on_disconnect)
        try:
            await adapter.connect()
        except AuthRequired:
            await self._close_adapter(adapter)
            return "auth_required"
        except Exception as exc:  # network, server or library failure: retried with a pause
            log.warning("connect failed: %s", type(exc).__name__)
            await self._close_adapter(adapter)
            return "failed"
        account_id = (adapter.me() or {}).get("id")
        if account_id != self._expected:
            log.warning("the restored session is another account")
            await self._close_adapter(adapter)
            return "auth_required"
        self._generation += 1
        self._adapter, self._account_id = adapter, account_id
        return "ready"

    @staticmethod
    async def _close_adapter(adapter):
        if adapter is None:
            return
        try:
            await adapter.close()
        except Exception as exc:  # closing a connection that already broke
            log.info("close failed: %s", type(exc).__name__)
