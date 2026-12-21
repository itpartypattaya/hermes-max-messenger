"""Requirements for the bridge hook on the event loop of the gateway.

What a person relies on:
- while the sidecar hangs or `bridge.db` is locked, a message in a bridge topic holds up nothing else: other
  chats and tools of Hermes go on, and so do other bridge topics;
- the message itself never reaches the model, whatever fails, and the person still hears what came of it;
- the hook answers without waiting for the sidecar: meanwhile Hermes holds the topic's session busy, and a
  `/skill` command typed into a busy session goes to the model past the hook (Hermes 0.23.4 and 1.0.6);
- messages of one topic reach the sidecar in the order they were written, although Hermes dispatches the
  second one while the first is still being looked at;
- the bot token and the data dir are those of the Hermes profile that got the message.

`dispatch` calls the hook as `ainvoke_hook` of Hermes does. The databases are real, the sidecar is a stand-in.
"""
import asyncio
import contextvars
import inspect
import sqlite3
import threading
import time
import unittest

import test_bridge_hook as group
import test_dm_hook as dm
from _helpers import plugin_module

bridge_mod = plugin_module("bridge")
hooks_mod = plugin_module("hooks")
drafts_mod = plugin_module("drafts")

SKIP = "skip"
HANG = 1.0          # how long the stand-in sidecar holds a request
SMOOTH = 0.4        # the longest pause of the loop that still counts as going on


async def dispatch(hook, event):
    answer = hook(event=event)
    return await answer if inspect.isawaitable(answer) else answer


async def settled():
    """Everything the hook left running is done."""
    while rest := asyncio.all_tasks() - {asyncio.current_task()}:
        await asyncio.wait(rest)


async def longest_pause(work):
    """The longest time another coroutine of the loop did not get its turn while `work` ran."""
    ticks = [time.monotonic()]

    async def tick():
        while True:
            await asyncio.sleep(0.01)
            ticks.append(time.monotonic())
    ticking = asyncio.create_task(tick())
    await asyncio.sleep(0.05)
    await work
    ticking.cancel()
    ticks.append(time.monotonic())
    return max(b - a for a, b in zip(ticks, ticks[1:]))


class Sidecar:
    """Requests in the order they came; `hold(args)` seconds each; an answer, or an exception to raise."""

    def __init__(self, hold=lambda args: 0.0, answer=None):
        self.hold, self.answer = hold, answer or {"ok": True, "status": "accepted"}
        self.came, self.done = [], []

    def __call__(self, data_dir, op, args, timeout):
        self.came.append(args["tg_message_id"])
        time.sleep(self.hold(args))
        self.done.append(args["tg_message_id"])
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class LoopChecks:
    """The checks for both layouts; the subclasses give the harness and the messages."""

    def raw_hook(self, call, *, notify=None, data_dir=None, sync=None):
        return hooks_mod.make_hooks(
            data_dir or (lambda: self.data_dir), self.config(), drafts=drafts_mod.Drafts(), sync=sync, call=call,
            notify=notify or (lambda bridge, reply_to, text, thread_id=None: self.notices.append((reply_to, text))),
        )["pre_gateway_dispatch"]

    def message(self, message_id=7100, **over):
        e = self.event(**over)
        e.message_id = str(message_id)
        return e

    def test_a_hanging_sidecar_does_not_hold_up_the_loop(self):
        for text in ("Буду в 18:00", "!скрыть"):
            with self.subTest(text=text):
                call = Sidecar(hold=lambda args: HANG)
                hook = self.raw_hook(call)

                async def work():
                    self.assertEqual((await dispatch(hook, self.message(text=text)))["action"], SKIP)
                    await settled_but_ticking()

                async def settled_but_ticking():
                    while not call.done:
                        await asyncio.sleep(0.01)
                pause = asyncio.run(longest_pause(work()))
                self.assertEqual(call.came, [7100])
                self.assertLess(pause, SMOOTH, "the rest of Hermes stood still")

    def test_a_locked_database_does_not_hold_up_the_loop_and_keeps_the_message_from_the_model(self):
        for name in ("bridge.db", "bridge.db-wal", "bridge.db-shm"):
            (self.data_dir / name).unlink(missing_ok=True)
        db = sqlite3.connect(str(self.data_dir / "bridge.db"), isolation_level=None)  # rollback journal
        db.execute("CREATE TABLE topics (tg_chat_id INTEGER)")
        db.execute("BEGIN EXCLUSIVE")
        verdicts = []

        async def work():
            verdicts.append(await dispatch(self.raw_hook(Sidecar()), self.message()))
        try:
            pause = asyncio.run(longest_pause(work()))
        finally:
            db.execute("ROLLBACK")
            db.close()
        self.assertEqual(verdicts[0]["action"], SKIP)
        self.assertLess(pause, SMOOTH)

    def test_the_answer_of_the_hook_does_not_wait_for_the_sidecar(self):
        release = threading.Event()
        reached = []

        def call(data_dir, op, args, timeout):
            reached.append(release.wait(5))
            return {"ok": False, "status": "sidecar_down"}

        async def main():
            verdict = await dispatch(self.raw_hook(call), self.message())
            before = list(reached), list(self.notices)
            release.set()
            await settled()
            return verdict, before
        verdict, before = asyncio.run(main())
        self.assertEqual(verdict["action"], SKIP)
        self.assertEqual(before, ([], []), "the hook was done while the sidecar still held the message")
        self.assertEqual(reached, [True], "the hand-over outlives the answer of the hook")
        self.assertEqual([(m, "❌" in text) for m, text in self.notices], [(7100, True)])

    def test_a_hand_over_that_fails_still_reaches_the_person(self):
        for answer in ({"ok": False, "status": "sidecar_timeout"}, {"ok": False, "status": "sidecar_down"},
                       OSError("socket"), "not a dict"):
            with self.subTest(answer=answer):
                self.notices.clear()

                async def main():
                    verdict = await dispatch(self.raw_hook(Sidecar(answer=answer)), self.message())
                    await settled()
                    return verdict
                self.assertEqual(asyncio.run(main())["action"], SKIP)
                self.assertEqual([m for m, _ in self.notices], [7100])

    def test_a_loop_that_takes_no_more_work_keeps_the_message_from_the_model(self):
        async def main():
            await asyncio.get_running_loop().shutdown_default_executor()  # as when the gateway stops
            return await dispatch(self.raw_hook(Sidecar()), self.message())
        self.assertEqual(asyncio.run(main())["action"], SKIP)

    def test_a_cancelled_dispatch_ends_as_cancelled_and_not_with_an_answer_that_lets_it_through(self):
        entered, release = threading.Event(), threading.Event()

        def slow_dir():
            entered.set()
            release.wait(5)
            return self.data_dir

        async def main():
            task = asyncio.create_task(dispatch(self.raw_hook(Sidecar(), data_dir=slow_dir), self.message()))
            while not entered.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            try:
                return await task
            except asyncio.CancelledError:
                return "cancelled"
            finally:
                release.set()
        self.assertEqual(asyncio.run(main()), "cancelled")

    def test_two_quick_messages_of_one_topic_keep_their_order(self):
        # the first is slower at both steps: the lookup and the sidecar
        first_lookup = threading.Event()

        def data_dir():
            if not first_lookup.is_set():
                first_lookup.set()
                time.sleep(0.2)
            return self.data_dir
        call = Sidecar(hold=lambda args: 0.2 if args["tg_message_id"] == 1 else 0.0)
        hook = self.raw_hook(call, data_dir=data_dir)

        async def main():
            await asyncio.gather(*(dispatch(hook, self.message(i, text=f"сообщение {i}")) for i in (1, 2, 3)))
            await settled()
        asyncio.run(main())
        self.assertEqual((call.came, call.done), ([1, 2, 3], [1, 2, 3]))

    def test_the_hook_works_in_the_profile_that_got_the_message(self):
        profile = contextvars.ContextVar("profile", default="launch")
        seen = []

        def data_dir():
            seen.append(("lookup", profile.get()))
            return self.data_dir

        def call(*a):
            seen.append(("sidecar", profile.get()))
            return {"ok": False, "status": "sidecar_down"}

        async def main():
            token = profile.set("routed")
            hook = self.raw_hook(call, data_dir=data_dir,
                                 notify=lambda *a: seen.append(("token", profile.get())))
            await dispatch(hook, self.message())
            profile.reset(token)  # Hermes leaves the scope right after the dispatch
            await settled()
        asyncio.run(main())
        self.assertEqual({step for step, _ in seen}, {"lookup", "sidecar", "token"})
        self.assertEqual({where for _, where in seen}, {"routed"}, seen)


class GroupLoopTest(LoopChecks, group.HookCase):
    config, event = staticmethod(group.config), staticmethod(group.event)


class DirectChatLoopTest(LoopChecks, dm.DmCase):
    config = staticmethod(dm.config)

    @staticmethod
    def event(text="Буду в 18:00", **over):
        if text.startswith("!"):  # a command answers a message of the person
            over.setdefault("quote", dm.quoted(dm.POST_A, dm.TOPIC_A))
        return dm.event(text, **over)

    def test_a_topic_whose_message_hangs_holds_up_no_other_topic(self):
        release = threading.Event()
        done = []

        def call(data_dir, op, args, timeout):
            if args["thread_id"] == dm.TOPIC_A:
                release.wait(5)
            done.append(args["thread_id"])
            return {"ok": True, "status": "accepted"}
        hook = self.raw_hook(call)

        async def main():
            await dispatch(hook, self.message(1))
            await dispatch(hook, self.message(2, thread_id=dm.TOPIC_B))
            own = await dispatch(hook, self.message(3, thread_id=dm.OWN_TOPIC))
            for _ in range(200):
                if done:
                    break
                await asyncio.sleep(0.01)
            other_first = list(done)
            release.set()
            await settled()
            return own, other_first
        own, other_first = asyncio.run(main())
        self.assertIsNone(own, "the person's own topic goes to the agent meanwhile")
        self.assertEqual(other_first, [dm.TOPIC_B])
        self.assertEqual(done, [dm.TOPIC_B, dm.TOPIC_A])


class KickTest(unittest.TestCase):
    def test_a_kick_reads_the_token_in_a_thread_and_in_the_scope_of_the_caller(self):
        profile = contextvars.ContextVar("profile", default="launch")
        read, sent = [], threading.Event()

        def secret(name):
            read.append((profile.get(), threading.current_thread() is threading.main_thread()))
            return "123456:SECRET-BOT-TOKEN"

        def call(*a):
            sent.set()
            return {"ok": True, "status": "ok"}
        sync = bridge_mod.Sync(lambda: None, group.config(), get_secret=secret, call=call)
        token = profile.set("routed")
        sync.kick()
        profile.reset(token)
        self.assertTrue(sent.wait(5))
        self.assertEqual(read, [("routed", False)])


if __name__ == "__main__":
    unittest.main()
