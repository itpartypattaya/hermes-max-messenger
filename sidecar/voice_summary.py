"""Summaries of long voice messages of the bridge: one short Hermes process at a time.

The bridge hands over a posted voice message (its bytes are still in memory); here it is written to a
folder of its own under `<data dir>/voice-tmp/` and `hermes max-messenger voice-summary --in --out`
runs there: no shell, no stdin, `HERMES_HOME` of the gateway (the profile whose speech-to-text, model
and keys the owner chose), and the folder as `TMPDIR`, so Hermes' own temp copies land in it too. The
folder goes after every outcome, a kill included; a sidecar start (a new `Summaries`) removes what a
crash left.

At most `LIMIT` voice messages wait or run (≤ 50 MB with the 10 MB cap of a file); beyond that a voice
message gets no summary. The queue lives in memory: a restart loses what waits, the voice messages
stay as they are. The answer goes to `done(job, about, ask)`; the bridge decides whether it still
applies. The log holds codes and seconds only, never the answer.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections import deque
from pathlib import Path
from subprocess import DEVNULL

logger = logging.getLogger("max_messenger.sidecar.voice_summary")

LIMIT = 5
TIMEOUT = 300.0
_CODE = re.compile(r"[a-z_]{1,40}")


def _answer(out: Path) -> dict:
    try:
        data = json.loads(out.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"error": "no_answer"}
    except (OSError, ValueError):
        return {"error": "bad_answer"}
    if isinstance(data, dict) and isinstance(data.get("about"), str) and data["about"].strip() \
            and isinstance(data.get("ask", ""), str):
        return {"about": data["about"], "ask": data.get("ask", "")}
    error = data.get("error") if isinstance(data, dict) else None
    return {"error": error if isinstance(error, str) and _CODE.fullmatch(error) else "bad_answer"}


class Summaries:
    def __init__(self, work_dir: Path, *, done, spawn=None, timeout=TIMEOUT):
        self._dir = Path(work_dir)
        shutil.rmtree(self._dir, ignore_errors=True)  # made once per sidecar start: what a crash left
        self._done = done
        self._spawn = spawn or asyncio.create_subprocess_exec
        self._timeout = timeout
        self._jobs = deque()
        self._running = False
        self._task = None

    @property
    def task(self):
        return self._task

    def add(self, job, audio: bytes, hermes: str, home: str) -> bool:
        """Queue a summary (no I/O here); False when `LIMIT` already wait or run."""
        if len(self._jobs) + self._running >= LIMIT:
            return False
        self._jobs.append((job, audio, hermes, home))
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._work())
        return True

    def clear(self):
        """Drop what waits (the one running finishes; its answer goes to `done`, which may ignore it)."""
        self._jobs.clear()

    async def idle(self):
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)

    async def close(self):
        self._jobs.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _work(self):
        while self._jobs:
            job, audio, hermes, home = self._jobs.popleft()
            self._running = True
            started = time.monotonic()
            try:
                answer = await self._run(audio, hermes, home)
                if "error" in answer:
                    logger.info("voice summary: none (%s)", answer["error"])
                    continue
                logger.info("voice summary: ready in %d s", time.monotonic() - started)
                await self._done(job, answer["about"], answer["ask"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one voice message never stops the others
                logger.warning("voice summary: failed (%s)", type(exc).__name__)
            finally:
                self._running = False

    async def _run(self, audio: bytes, hermes: str, home: str) -> dict:
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(dir=self._dir))
        try:
            voice, out = folder / "voice.ogg", folder / "out.json"
            voice.write_bytes(audio)
            env = {**os.environ, "HERMES_HOME": home, "TMPDIR": str(folder)}
            try:
                proc = await self._spawn(hermes, "max-messenger", "voice-summary", "--in", str(voice),
                                         "--out", str(out), cwd=str(folder), env=env,
                                         stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)
            except OSError:
                return {"error": "not_started"}
            try:
                code = await asyncio.wait_for(proc.wait(), timeout=self._timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return {"error": "timeout"}
            return _answer(out) if code == 0 else {"error": "exit_nonzero"}
        finally:
            shutil.rmtree(folder, ignore_errors=True)
