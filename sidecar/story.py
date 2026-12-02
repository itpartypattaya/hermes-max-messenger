"""A story of the account (0.9.0): a picture made into a 1080×1920 story picture, frozen, published once.

`Stories.prepare(path)` reads the picture the agent names (a JPEG, PNG or WebP of at most `LIMIT`), copies it into
`<data dir>/stories/` and has ffmpeg fit it whole into 1080×1920 over a blurred, darkened copy of itself. The
picture keeps to the top `FREE_FROM` pixels: PyMax 2.5.0 draws the link button at a fixed place (`y` 0.9 ± 0.0275
of the height, 1675–1781 px), which must not cover it. The result is frozen: read-only, and its sha256 kept in
the draft. `publish` checks the file against that sum before it is uploaded, so the person says yes to the very
picture that is published. No ffmpeg on the machine: no story (`ffmpeg_missing`).

`check_link` admits only an https link with a host and no login in it; a punycode host is shown decoded, so a
look-alike domain is seen for what it is. Who sees a story is what MAX decides for the account (`settings` 1 in
PyMax, not documented): the plugin says "the account's contacts, 48 hours" and does not claim more.
Videos are not in this version.
"""
import asyncio
import hashlib
import logging
import os
import secrets
import shutil
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from .contract import NotSent, NotUploaded

logger = logging.getLogger("max_messenger.sidecar.story")

LIMIT = 20 * 1024 * 1024
WIDTH, HEIGHT = 1080, 1920
FREE_FROM = 1640           # the picture stays above this line; the link button of PyMax is at 1675–1781 px
LINK_LIMIT = 500   # the link is shown whole in a caption of at most 1024
FFMPEG_TIMEOUT = 60.0
PREPARE_WORST = FFMPEG_TIMEOUT + 5   # reading and copying the picture, then ffmpeg
PUBLISH_TIMEOUT = 30.0     # the upload of the picture, the story itself, reading it back
KEEP = 24 * 3600
# the background is cut to 9:16 first and only then scaled: a picture of 12000x1 never becomes a frame millions
# of pixels wide on the way (Codex review)
FILTER = (f"[0:v]crop=w='min(iw,ih*{WIDTH}/{HEIGHT})':h='min(ih,iw*{HEIGHT}/{WIDTH})',scale={WIDTH}:{HEIGHT},"
          f"boxblur=40:2,eq=brightness=-0.3[bg];"
          f"[0:v]scale={WIDTH}:{FREE_FROM}:force_original_aspect_ratio=decrease[fg];"
          f"[bg][fg]overlay=(W-w)/2:({FREE_FROM}-h)/2,format=yuvj420p")


class StoryError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _int(value) -> bool:
    return type(value) is int  # noqa: E721 - bool is not an id


def _is_image(data: bytes) -> bool:
    return (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n")
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def check_link(link):
    """`({"url", "host", "host_shown", "punycode"}, None)` for an https link with a host, else `(None, code)`.

    No control, format (bidi, zero-width) or space characters anywhere; a host of letters, digits, dots and
    dashes only. `host` is its ASCII (punycode) form, `host_shown` the letters a person reads, and `punycode`
    says the shown host is not plain Latin, whichever form it came in (a Cyrillic "а" in "аpple.com" too)."""
    if (not isinstance(link, str) or not link or len(link) > LINK_LIMIT
            or any(unicodedata.category(c)[0] in "CZ" for c in link)):
        return None, "invalid_link"
    try:
        parts = urlsplit(link)
        host = parts.hostname
        login = parts.username is not None or parts.password is not None or "@" in parts.netloc
    except ValueError:
        return None, "invalid_link"
    if parts.scheme != "https" or not host or login or not all(c.isalnum() or c in ".-" for c in host):
        return None, "invalid_link"
    try:
        ascii_host = host.encode("idna").decode("ascii")
        shown = ascii_host.encode("ascii").decode("idna")
    except (UnicodeError, ValueError):  # a label too long or a broken punycode label
        return None, "invalid_link"
    return {"url": link, "host": ascii_host, "host_shown": shown, "punycode": not shown.isascii()}, None


async def _run_ffmpeg(args, timeout) -> int:
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        return await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1


class Stories:
    def __init__(self, folder, *, run=_run_ffmpeg, which=shutil.which, clock=time.time):
        self._folder = Path(folder)
        self._run, self._which, self._clock = run, which, clock

    def clean(self):
        """Remove story pictures older than a day; the sidecar calls it at start too."""
        if not self._folder.is_dir():
            return
        old = self._clock() - KEEP
        for path in self._folder.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < old:
                    os.chmod(path, 0o600)  # frozen pictures are read-only
                    path.unlink()
            except OSError as exc:
                logger.warning("story: an old picture was not removed (%s)", type(exc).__name__)

    async def prepare(self, image_path):
        """`(the frozen story picture, its sha256)`, or `StoryError` with a status code."""
        ffmpeg = self._which("ffmpeg")
        if not ffmpeg:
            raise StoryError("ffmpeg_missing")
        source = Path(image_path)
        try:
            if not source.is_file():
                raise StoryError("file_not_found")
            with source.open("rb") as f:
                data = f.read(LIMIT + 1)  # never more than the limit in memory, however big the file is
        except OSError:
            raise StoryError("file_not_found") from None
        if len(data) > LIMIT:
            raise StoryError("too_big")
        if not _is_image(data):
            raise StoryError("not_an_image")
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clean()
        name = secrets.token_hex(8)
        own, out = self._folder / f"{name}.in", self._folder / f"{name}.jpg"
        fd = os.open(own, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)  # ffmpeg reads our copy: the agent's file may change while it works
        try:
            code = await self._run([ffmpeg, "-v", "error", "-y", "-i", str(own), "-filter_complex", FILTER,
                                    "-frames:v", "1", "-q:v", "2", str(out)], FFMPEG_TIMEOUT)
        finally:
            own.unlink(missing_ok=True)
        frozen = out.read_bytes() if code == 0 and out.is_file() else b""
        if not frozen.startswith(b"\xff\xd8\xff"):
            out.unlink(missing_ok=True)
            logger.warning("story: ffmpeg did not make a picture (exit %s)", code)
            raise StoryError("not_an_image")
        os.chmod(out, 0o400)
        logger.info("story: a picture of %d bytes is ready", len(frozen))
        return out, hashlib.sha256(frozen).hexdigest()


def _shows(back, story_id, link) -> bool:
    """The story read back is this one, with exactly the link given (or none)."""
    if not back or back.get("id") != story_id:
        return False
    urls = [layer["clickable_link"].get("url") for layer in back.get("layers") or []
            if isinstance(layer.get("clickable_link"), dict)]  # other layers (a sticker, text) carry no link
    return urls == ([link] if link is not None else [])


async def publish(adapter, journal, key, *, path, digest, link, account_id, timeout, track):
    """Publish the frozen picture once, read the story back; the same states as a send (`send.deliver`)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    def step(state, story_id=None, **extra):
        ids = {"max_message_id": story_id} if story_id is not None else {}
        journal.record(key, state, chat_id=account_id, source="tool", **ids, **extra)
        track(state, story_id)
        return state, story_id

    try:
        data = Path(path).read_bytes()
    except OSError:
        return step("failed_before_send", reason="file_failed")
    if hashlib.sha256(data).hexdigest() != digest:
        logger.warning("story: the picture changed after the preview; not published")
        return step("failed_before_send", reason="file_changed")
    step("started")
    try:
        sent = await asyncio.wait_for(adapter.send_story(data, link), timeout=timeout)
    except NotUploaded:
        return step("failed_before_send", reason="file_failed")
    except NotSent:
        return step("failed_before_send", reason="max_refused")
    except Exception as exc:  # timeout, lost connection, an answer PyMax could not read
        logger.warning("story: outcome unknown (%s)", type(exc).__name__)
        return step("unknown", reason="timeout" if isinstance(exc, asyncio.TimeoutError) else "error")
    story_id = (sent or {}).get("id")
    if not _int(story_id):
        return step("unknown", reason="no_id")
    step("sent", story_id)
    try:
        back = await asyncio.wait_for(adapter.story(story_id), timeout=max(deadline - loop.time(), 0.01))
    except Exception as exc:  # the story is in MAX; only the check could not be made
        logger.warning("story: read back failed (%s)", type(exc).__name__)
        back = None
    if _shows(back, story_id, link):
        return step("sent_verified", story_id)
    return step("sent_unverified", story_id, reason="mismatch" if back else "not_read_back")
