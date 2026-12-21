"""Requirements for summaries of long voice messages in the bridge (plan 2026-12-01-max-voice-summary v2).

What a person relies on:
- a MAX voice message of a minute or more, once posted, gets two lines in its caption: "🤖 О чём: …" and
  "👉 Итог: …" (no upshot line when there is none), right under the voice line, whatever the sender's
  name holds; the caption stays within Telegram's 1024 units, and a long text is cut, not the summary;
- a shorter voice message, one of unknown length, one that went as text, or any voice message while the
  summary is off gets no summary and no Hermes process;
- the summary is made by a short Hermes process: `hermes max-messenger voice-summary --in --out`, no
  shell, no stdin, in a folder of its own that is also its temp dir, with the Hermes home of the gateway;
  the folder is gone after every outcome, and on a sidecar start;
- whatever goes wrong (an error answer, garbage, a non-zero exit, no answer, a slow process, a Telegram
  refusal) leaves the caption as it was and the bridge posting; a slow process is killed; Telegram's
  429 gets one more try after its pause;
- the voice message is posted once even when the summary queue is full, and a reply to it still goes
  to MAX;
- turning the bridge or the summary off, or moving the bridge to another chat, drops what waits; a
  summary that comes back afterwards is not put anywhere; stopping the sidecar kills the process;
- the log holds no text: no summary, caption, name or file URL.

Hermes is a stand-in process here (what it got is recorded); the real one ran live on 02.12.2026.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _fake_max import FakeConnection
from _helpers import POSIX, sidecar_module
from test_sidecar_bridge import DM, PEER, T0, TG_CHAT, FakeTelegram, msg, settings, user
from test_sidecar_dm import TG_DM, DmCase, DmTelegram
from test_sidecar_voice import OGG, URL, Fetch, VoiceCase, voice, with_attaches

bridge_mod = sidecar_module("bridge")
links_mod = sidecar_module("links")
telegram_mod = sidecar_module("telegram")
contract = sidecar_module("contract")
summary_mod = sidecar_module("voice_summary")
text_mod = sidecar_module("text")

HERMES = "/home/u/.local/bin/hermes"
HOME = "/home/u/.hermes"
VS = {"min_seconds": 60, "hermes": HERMES, "hermes_home": HOME}
ANSWER = {"about": "кандидаты на вакансию менеджера", "ask": "второе собеседование в четверг"}


class Proc:
    def __init__(self):
        self.returncode, self.killed = None, False
        self._done = asyncio.Event()

    async def wait(self):
        await self._done.wait()
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self._done.set()

    def kill(self):
        self.killed = True
        self.finish(-9)


class Spawn:
    """`asyncio.create_subprocess_exec` of a stand-in Hermes: records the call, then answers as told."""

    def __init__(self):
        self.calls, self.procs, self.next = [], [], []
        self.default = ANSWER

    async def __call__(self, *argv, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        voice_file = Path(argv[argv.index("--in") + 1])
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": env, "stdin": stdin, "stdout": stdout,
                           "stderr": stderr, "audio": voice_file.read_bytes(),
                           "dir_mode": os.stat(voice_file.parent).st_mode & 0o777})
        proc = Proc()
        self.procs.append(proc)
        what = self.next.pop(0) if self.next else self.default
        if what != "hang":
            self.answer(len(self.procs) - 1, what)
        return proc

    def answer(self, index, what):
        call, proc = self.calls[index], self.procs[index]
        out = Path(call["argv"][call["argv"].index("--out") + 1])
        if isinstance(what, tuple):  # an answer, then this exit code
            out.write_text(json.dumps(what[0], ensure_ascii=False), encoding="utf-8")
            proc.finish(what[1])
        elif isinstance(what, dict):
            out.write_text(json.dumps(what, ensure_ascii=False), encoding="utf-8")
            proc.finish(0)
        elif isinstance(what, str):
            out.write_text(what, encoding="utf-8")
            proc.finish(0)
        else:
            proc.finish(what)  # an exit code, no answer written


class EditingTelegram(FakeTelegram):
    async def delete_messages(self, chat_id, message_ids):
        await asyncio.sleep(0)
        raise contract.TelegramError(400)  # Telegram refuses: the bridge marks the post instead

    async def edit_caption(self, chat_id, message_id, caption):
        self.wire.edit_tries += 1
        await asyncio.sleep(0)
        if self.wire.edit_errors:
            raise self.wire.edit_errors.pop(0)
        self.wire.edits.append({"chat_id": chat_id, "message_id": message_id, "caption": caption})


class SummaryCase(VoiceCase):
    timeout = 5.0

    def setUp(self):
        self.spawn = Spawn()
        super().setUp()
        self.wire.edits, self.wire.edit_errors, self.wire.edit_tries = [], [], 0

    def make_bridge(self):
        self.voice_dir = Path(self.tmp.name) / "voice-tmp"
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.db, clock=self.clock),
            telegram_factory=lambda token: EditingTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch, per_minute=self.per_minute,
            voice_dir=self.voice_dir, spawn_voice=self.spawn, voice_timeout=self.timeout)

    def configure(self, **over):
        over.setdefault("voice_summary", dict(VS))
        return super().configure(**over)

    def long_voice(self, mid=1, ms=60000, text=""):
        return with_attaches(msg(mid, DM, PEER, text, t=T0 + mid), voice(duration_ms=ms))

    def post_only(self, *messages):
        """Live messages, waiting for their posts but not for summaries (a stand-in may hang)."""
        for m in messages:
            self.max.add(m)
            self.go(self.bridge.on_message(dict(m)))
        self.go(self._posted())

    async def _posted(self):
        while self.bridge._task is not None and not self.bridge._task.done():
            await asyncio.sleep(0)

    def leftovers(self):
        return sorted(p.name for p in self.voice_dir.iterdir()) if self.voice_dir.exists() else []


class SummaryTest(SummaryCase):
    def test_a_long_voice_message_gets_two_lines_under_its_voice_line(self):
        self.configure()
        self.incoming(self.long_voice())
        post = self.voices()[0]
        self.assertEqual(len(self.wire.edits), 1)
        edit = self.wire.edits[0]
        self.assertEqual((edit["chat_id"], edit["message_id"]), (TG_CHAT, post["message_id"]))
        lines = edit["caption"].split("\n")
        self.assertEqual(lines[:2], post["text"].split("\n")[:2])
        self.assertIn("🎤", lines[1])
        self.assertEqual(lines[2:4], ["🤖 О чём: кандидаты на вакансию менеджера",
                                      "👉 Итог: второе собеседование в четверг"])
        self.assertEqual(len(self.wire.posts), 1, "the summary edits the post, it posts nothing new")

    def test_hermes_runs_alone_in_its_own_folder_with_the_gateways_home(self):
        self.configure()
        self.incoming(self.long_voice())
        self.assertEqual(len(self.spawn.calls), 1)
        call = self.spawn.calls[0]
        folder = Path(call["cwd"])
        self.assertEqual(folder.parent, self.voice_dir)
        self.assertEqual(call["argv"], [HERMES, "max-messenger", "voice-summary", "--in", str(folder / "voice.ogg"),
                                        "--out", str(folder / "out.json")])
        self.assertEqual(call["audio"], OGG)
        self.assertEqual(call["env"]["HERMES_HOME"], HOME)
        self.assertEqual(call["env"]["TMPDIR"], str(folder), "Hermes' own temp copies land in the folder too")
        self.assertEqual(call["stdin"], subprocess.DEVNULL)
        self.assertEqual((call["stdout"], call["stderr"]), (subprocess.DEVNULL, subprocess.DEVNULL))
        if POSIX:
            self.assertEqual(call["dir_mode"], 0o700)
        self.assertEqual(self.leftovers(), [], "the folder is gone afterwards")

    def test_no_summary_for_short_unknown_textual_or_switched_off(self):
        self.configure()
        self.incoming(self.long_voice(1, ms=59999), self.long_voice(2, ms=None))
        self.fetch.errors.append(TimeoutError())
        self.incoming(self.long_voice(3))  # went as text: the file never came
        self.configure(voice_summary=None)
        self.incoming(self.long_voice(4, ms=300000))
        self.assertEqual(len(self.wire.posts), 4)
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.wire.edits, [])

    def test_no_upshot_means_one_line(self):
        self.spawn.default = {"about": "просто поздоровался", "ask": ""}
        self.configure()
        self.incoming(self.long_voice())
        caption = self.wire.edits[0]["caption"]
        self.assertIn("🤖 О чём: просто поздоровался", caption)
        self.assertNotIn("Итог", caption)

    def test_a_mic_in_the_name_and_a_long_text_do_not_push_the_summary_out(self):
        self.max.people[PEER] = user(PEER, "Олег 🎤 Вокал")
        self.configure()
        self.incoming(self.long_voice(text="слово " * 400))
        caption = self.wire.edits[0]["caption"]
        lines = caption.split("\n")
        self.assertIn("Олег 🎤 Вокал", lines[0])
        self.assertTrue(lines[1].startswith("🎤 голосовое"))
        self.assertEqual(lines[2], "🤖 О чём: кандидаты на вакансию менеджера")
        self.assertEqual(lines[3], "👉 Итог: второе собеседование в четверг")
        self.assertLessEqual(text_mod.utf16_len(caption), 1024)
        self.assertTrue(caption.endswith(bridge_mod.CUT_MARK), "the text is what gets cut")
        self.assertEqual(caption.count(bridge_mod.CUT_MARK), 1)


class FailureTest(SummaryCase):
    timeout = 0.2

    def test_a_failed_summary_leaves_the_caption_and_the_bridge_goes_on(self):
        # (ANSWER, 1): the command broke after writing; an answer counts only with exit 0 (the contract)
        self.spawn.next = [{"error": "stt_failed"}, "not json", {"about": ""}, 1, 0, (ANSWER, 1), "hang"]
        self.configure()
        for mid in range(1, 8):
            self.incoming(self.long_voice(mid))
        self.assertEqual(len(self.spawn.calls), 7)
        self.assertEqual(self.wire.edits, [])
        self.assertTrue(self.spawn.procs[6].killed, "a slow Hermes is killed")
        self.assertEqual(self.leftovers(), [])
        self.incoming(msg(10, DM, PEER, "а это текст", t=T0 + 10))
        self.assertEqual(len(self.wire.posts), 8)
        self.assertEqual(self.bridge.state()["telegram"], "ok")

    def test_telegram_429_gets_one_more_try_after_its_pause(self):
        self.wire.edit_errors = [contract.TelegramError(429, retry_after=3)]
        self.configure()
        self.incoming(self.long_voice())
        self.assertEqual(self.wire.edit_tries, 2)
        self.assertEqual(len(self.wire.edits), 1)
        self.assertIn(3, self.clock.slept)

    def test_any_other_refusal_ends_the_summary_but_not_the_bridge(self):
        self.wire.edit_errors = [contract.TelegramError(400), contract.TelegramError(429, retry_after=1),
                                 contract.TelegramError(429, retry_after=1)]
        self.configure()
        self.incoming(self.long_voice(1))
        self.assertEqual(self.wire.edit_tries, 1, "a 400 is not tried again")
        self.incoming(self.long_voice(2))
        self.assertEqual(self.wire.edit_tries, 3, "429 twice: one more try, then it is left")
        self.assertEqual(self.wire.edits, [])
        self.assertEqual(self.bridge.state()["telegram"], "ok")
        self.incoming(msg(10, DM, PEER, "дальше", t=T0 + 10))
        self.assertEqual(len(self.wire.posts), 3)


class DeletedTest(SummaryCase):
    async def _delete(self, mid=1):
        self.bridge.on_change({"kind": "delete", "chat_id": DM, "message_ids": [mid], "ttl": False})
        await self.bridge._reply_task

    def captions(self):
        return [e["caption"] for e in self.wire.edits]

    def test_a_summary_does_not_bring_back_the_caption_of_a_message_deleted_meanwhile(self):
        self.spawn.next = ["hang"]
        self.configure()
        self.post_only(self.long_voice(text="личное"))
        self.go(self._delete())
        self.assertEqual(self.captions(), [bridge_mod.DELETED_MARK])
        self.spawn.answer(0, ANSWER)
        self.go(self.bridge.idle())
        self.assertEqual(self.captions(), [bridge_mod.DELETED_MARK])

    def test_nor_does_its_second_try_after_a_429(self):
        self.wire.edit_errors = [contract.TelegramError(429, retry_after=3)]
        self.configure()

        async def deleted_during_the_pause(seconds):
            await self._delete()
        self.bridge._sleep = deleted_during_the_pause
        self.incoming(self.long_voice(text="личное"))
        self.assertEqual(self.captions(), [bridge_mod.DELETED_MARK])


class QueueTest(SummaryCase):
    def test_a_full_queue_posts_every_voice_message_once_and_keeps_replies(self):
        self.spawn.next = ["hang"]
        self.configure()
        self.post_only(*(self.long_voice(mid) for mid in range(1, 9)))
        self.assertEqual(len(self.voices()), 8)
        self.assertEqual(len(self.spawn.calls), 1, "one Hermes at a time")
        for mid in range(1, 9):
            self.assertTrue(self.bridge.links.seen(DM, mid), mid)
        self.post_only(msg(20, DM, PEER, "и текст", t=T0 + 20))
        self.assertEqual(len(self.wire.posts), 9)
        self.spawn.answer(0, ANSWER)
        self.go(self.bridge.idle())
        self.assertEqual(summary_mod.LIMIT, 5, "at most 5 voice messages (≤ 50 MB) wait or run")
        self.assertEqual(len(self.spawn.calls), summary_mod.LIMIT, "the rest beyond the queue got none")
        self.assertEqual(len(self.wire.edits), summary_mod.LIMIT)

    def test_turning_off_drops_what_waits_and_puts_nothing_anywhere(self):
        self.spawn.next = ["hang"]
        self.configure()
        self.post_only(self.long_voice(1), self.long_voice(2), self.long_voice(3))
        self.go(self.bridge.configure({"enabled": False}))
        self.spawn.answer(0, ANSWER)
        self.go(self.bridge.idle())
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertEqual(self.wire.edits, [])

    def test_summary_switched_off_or_another_chat_drops_what_waits(self):
        for change in ({"voice_summary": None}, {"chat_id": TG_CHAT - 1}):
            with self.subTest(change=change):
                self.spawn.next = ["hang"]
                self.configure()
                start = len(self.spawn.calls)
                self.post_only(self.long_voice(100 + 10 * start), self.long_voice(101 + 10 * start))
                over = {"voice_summary": dict(VS), **change}
                self.go(self.bridge.configure(settings(**over)))  # not `configure()`: it waits for Hermes
                self.spawn.answer(start, ANSWER)
                self.go(self.bridge.idle())
                self.assertEqual(len(self.spawn.calls), start + 1)
                self.assertEqual(self.wire.edits, [])

    def test_stopping_the_sidecar_kills_hermes_and_clears_the_folder(self):
        self.spawn.next = ["hang"]
        self.configure()
        self.post_only(self.long_voice(1))
        self.go(asyncio.sleep(0.01))
        self.assertEqual(len(self.spawn.calls), 1)
        self.go(self.bridge.close())
        self.assertTrue(self.spawn.procs[0].killed)
        self.assertEqual(self.leftovers(), [])
        self.bridge = self.make_bridge()  # tearDown closes it again

    def test_leftovers_of_a_crash_go_on_start(self):
        stale = self.voice_dir / "tmpabc"
        stale.mkdir(parents=True)
        (stale / "voice.ogg").write_bytes(OGG)
        self.restart()  # a new sidecar process makes a new bridge
        self.assertEqual(self.leftovers(), [])


class LogTest(SummaryCase):
    timeout = 0.2

    def test_the_log_holds_codes_only(self):
        self.max.people[PEER] = user(PEER, "Олег Уникальныйфамилия")
        self.spawn.next = [ANSWER, {"error": "stt_failed"}, "hang"]
        with self.assertLogs("max_messenger.sidecar", level="INFO") as logs:
            self.configure()
            for mid in (1, 2, 3):
                self.incoming(self.long_voice(mid, text="текст Секретноеслово"))
        joined = "\n".join(logs.output)
        for secret in ("кандидаты", "собеседование", "Уникальныйфамилия", "Секретноеслово", "SECRET-SIGNATURE",
                       URL, HERMES, HOME):
            self.assertNotIn(secret, joined)


class SettingsTest(unittest.TestCase):
    def test_the_summary_settings_are_checked_on_the_way_in(self):
        base = {"enabled": True, "chat_id": TG_CHAT, "thread_id": None, "group_ids": [], "token": "1:A"}
        parsed, _ = bridge_mod._parse({**base, "voice_summary": dict(VS)})
        self.assertEqual(parsed["voice_summary"], VS)
        self.assertIsNone(bridge_mod._parse(base)[0].get("voice_summary"))
        for bad in ("on", {"min_seconds": "60", "hermes": HERMES, "hermes_home": HOME},
                    {"min_seconds": 0, "hermes": HERMES, "hermes_home": HOME},
                    {"min_seconds": True, "hermes": HERMES, "hermes_home": HOME},
                    {"min_seconds": 60, "hermes": "", "hermes_home": HOME},
                    {"min_seconds": 60, "hermes": HERMES}):
            self.assertIsNone(bridge_mod._parse({**base, "voice_summary": bad}), bad)


class TelegramWireFormatTest(unittest.TestCase):
    def test_a_caption_edit_is_plain_text(self):
        self.assertEqual(telegram_mod.caption_payload(TG_CHAT, 7001, "🤖 О чём: x"),
                         {"chat_id": TG_CHAT, "message_id": 7001, "caption": "🤖 О чём: x"})


class DmEditingTelegram(DmTelegram):
    async def edit_caption(self, chat_id, message_id, caption):
        await asyncio.sleep(0)
        self.wire.edits.append({"chat_id": chat_id, "message_id": message_id, "caption": caption})


class DirectChatTest(DmCase):
    """0.5.0 layout: a topic per MAX chat in the person's direct chat with the bot."""

    def setUp(self):
        self.spawn = Spawn()
        super().setUp()
        self.wire.edits = []

    def make_bridge(self, notices=()):
        return bridge_mod.Bridge(
            FakeConnection(self.max), links_mod.Links(self.dir / "bridge.db", clock=self.clock),
            telegram_factory=lambda token: DmEditingTelegram(token, self.wire, self.clock),
            clock=self.clock, sleep=self.clock.sleep, fetch_media=self.fetch,
            voice_dir=self.dir / "voice-tmp", spawn_voice=self.spawn)

    def test_a_long_voice_message_in_its_topic_gets_the_summary_too(self):
        self.configure(voice_summary=dict(VS))
        self.incoming(with_attaches(msg(1, DM, PEER, "", t=T0 + 1), voice(duration_ms=75000)))
        posted = [p for p in self.wire.posts if "voice" in p]
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["thread_id"], self.thread(DM))
        self.assertEqual(len(self.wire.edits), 1)
        edit = self.wire.edits[0]
        self.assertEqual((edit["chat_id"], edit["message_id"]), (TG_DM, posted[0]["message_id"]))
        self.assertIn("🤖 О чём: кандидаты на вакансию менеджера", edit["caption"].split("\n"))


@unittest.skipUnless(POSIX, "sidecar.main needs fcntl")
class MainWiringTest(unittest.TestCase):
    def test_a_sidecar_start_clears_what_a_crash_left(self):
        main = sidecar_module("main")
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "voice-tmp" / "tmpabc"
            stale.mkdir(parents=True)
            (stale / "voice.ogg").write_bytes(OGG)

            async def go():
                dispatcher = main.make_dispatcher(Path(tmp))
                await dispatcher.aclose()
            asyncio.run(go())
            self.assertFalse(stale.exists())


@unittest.skipUnless(POSIX, "a real child process: linux and macos only")
class RealProcessTest(unittest.TestCase):
    """The real `asyncio.create_subprocess_exec`: what a child gets, and that a slow one is gone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.loop = asyncio.new_event_loop()
        self.done = []

    def tearDown(self):
        self.loop.close()
        self.tmp.cleanup()

    def hermes(self, body):
        script = self.dir / "hermes"
        script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n", encoding="utf-8")
        script.chmod(0o700)
        return str(script)

    async def done_cb(self, job, about, ask):
        self.done.append((job, about, ask))

    def run_one(self, hermes, timeout=10.0):
        summaries = summary_mod.Summaries(self.dir / "voice-tmp", done=self.done_cb, timeout=timeout)

        async def go():
            self.assertTrue(summaries.add({"n": 1}, OGG, hermes, "/nonexistent/home"))
            await summaries.idle()
        self.loop.run_until_complete(go())

    def test_the_child_gets_its_folder_home_and_no_stdin(self):
        hermes = self.hermes(
            "out = sys.argv[sys.argv.index('--out') + 1]\n"
            "about = '|'.join([os.environ['HERMES_HOME'], os.environ['TMPDIR'], os.getcwd(),\n"
            "                  str(sys.stdin.read() == ''), str(os.stat('voice.ogg').st_size)])\n"
            "open(out, 'w').write(json.dumps({'about': about, 'ask': ''}))")
        self.run_one(hermes)
        home, tmpdir, cwd, empty_stdin, size = self.done[0][1].split("|")
        self.assertEqual(home, "/nonexistent/home")
        # the same folder; compared resolved: on macOS /var is a link to /private/var, and the child's
        # getcwd() gives the resolved path while TMPDIR keeps the one it was given
        self.assertEqual(Path(tmpdir).resolve(), Path(cwd).resolve())
        self.assertEqual(Path(cwd).resolve().parent, (self.dir / "voice-tmp").resolve())
        self.assertEqual((empty_stdin, size), ("True", str(len(OGG))))
        self.assertEqual(list((self.dir / "voice-tmp").iterdir()), [])

    def test_a_slow_child_is_killed(self):
        pid_file = self.dir / "pid"
        hermes = self.hermes(f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)")
        started = time.monotonic()
        self.run_one(hermes, timeout=1.0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.done, [])
        pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(list((self.dir / "voice-tmp").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
