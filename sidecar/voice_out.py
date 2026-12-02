"""A voice message from a topic made into what MAX takes (0.8.0): Ogg Opus, mono, 48 kHz, 32 kbit/s.

MAX refused Telegram's voice notes as they are (`AUDIO_VALIDATION_FAILED`, PyMax #103, a live report on 2.4.1)
and took them after exactly this ffmpeg re-encode; PyMax 2.5.0 is not known to change it, and our own live test
is still to come. The voice goes through ffmpeg's stdin and stdout: nothing of it lands on disk. Without ffmpeg,
or when ffmpeg fails or takes too long, `convert` answers None and the voice goes as it came, as before.
"""
import asyncio
import logging
import shutil

from .media import ogg_seconds

logger = logging.getLogger("max_messenger.sidecar.voice_out")

TIMEOUT = 30.0
ARGS = ["-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-vn", "-map_metadata", "-1",
        "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", "-f", "ogg", "pipe:1"]


async def _run(args, data, timeout):
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(bytes(data)), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, b""
    return proc.returncode, out


async def convert(data, *, run=_run, which=shutil.which, timeout=TIMEOUT):
    """The voice re-encoded for MAX, or None (no ffmpeg, a failure, a timeout): then it goes as it came."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        logger.info("voice to MAX: no ffmpeg, sent as it came")
        return None
    try:
        code, out = await asyncio.wait_for(run([ffmpeg, *ARGS], data, timeout), timeout=timeout + 5)
    except Exception as exc:  # a timeout or ffmpeg that could not start
        logger.warning("voice to MAX: not re-encoded (%s), sent as it came", type(exc).__name__)
        return None
    if code != 0 or not out or not out.startswith(b"OggS") or ogg_seconds(out) is None:
        logger.warning("voice to MAX: not re-encoded (exit %s), sent as it came", code)
        return None
    return out
