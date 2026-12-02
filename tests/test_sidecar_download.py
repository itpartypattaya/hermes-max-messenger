"""Requirements for downloading one attachment of a MAX message for the agent (`max_download`, 0.7.0).

What a person relies on ("what is in the CV the candidate sent me in MAX?"):
- the agent names a message and the position of an attachment in `attachments` of `max_history`; a photo or
  a file lands in a local file, and the answer gives its path, kind, size and (for a file) its name, so the
  agent can open it with its own tools;
- nothing secret leaves the sidecar: no MAX link, token or CDN host in the answer or in the log;
- the file name of another person can never put the file outside the downloads folder or hide its real
  extension;
- a file MAX marks `unsafe` is never downloaded (as in the bridge); a file over the limit neither, and when
  its size is known MAX's CDN is not even asked;
- a broken download leaves nothing behind, a leftover of a crash is never taken for the file, and asking
  again gets the whole file;
- the same attachment asked twice is one file and one download (idempotent);
- downloads older than a day are removed: CVs of other people do not pile up on the server;
- a forwarded file is found by the outer message (MAX gives its link by the ids of the message that carries
  it, checked live 02.12.2026);
- wrong arguments or a connection that is not ready never reach MAX; a silent MAX is a timeout, not a hang.

MAX data is shaped like `model_dump()` of PyMax 2.5.0 as seen live (see `test_sidecar_media_forward`): PHOTO
carries a signed `base_url` and `photo_id`; FILE carries `file_id`, `name`, `size`, `token`, and its link
comes from `get_file_by_id` as `{url, unsafe}`.
"""
import asyncio
import json
import logging
import os
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path

from _fake_max import FakeConnection
from _helpers import POSIX, sidecar_module

download = sidecar_module("download")
media = sidecar_module("media")

ME, PEER = 1001, 2002
CHAT, MSG = 11, 77
NOW = time.time()  # the files a download writes carry the real time: the clean-up must see them as fresh
PHOTO_URL = "https://i.oneme.ru/i?r=SECRET-PHOTO-SIGNATURE&expires=1796310000"
FILE_URL = "https://fd.oneme.ru/getfile?sig=SECRET-FILE-SIGNATURE&expires=1796310000"
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8X" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"x" * 300
NAME = "Резюме Иванова.pdf"
SECRETS = ("https://", "oneme", "SECRET", "token", "expires")


def photo(pid=501, url=PHOTO_URL):
    return {"type": "PHOTO", "base_url": url, "width": 1200, "height": 1600, "photo_id": pid,
            "photo_token": "SECRET-PHOTO-TOKEN", "preview_data": None}


def document(fid=601, name=NAME, size=len(PDF)):
    return {"type": "FILE", "file_id": fid, "name": name, "size": size, "token": "SECRET-FILE-TOKEN"}


def message(*attaches, mid=MSG, link=None, text="резюме"):
    return {"id": mid, "chat_id": None, "sender": PEER, "text": text, "time": 1_700_000_000_000, "type": "USER",
            "attaches": list(attaches), "elements": [], "link": link, "status": None}


class DownloadMax:
    """The part of the PyMax adapter a download uses: `get_message` and `file_url`."""

    def __init__(self, messages=None, unsafe=False, delay=0.0):
        self.messages = messages if messages is not None else {(CHAT, MSG): message(photo(), document())}
        self.unsafe = unsafe
        self.delay = delay
        self.url_delay = 0.0
        self.errors = {}  # request name → exception it raises (an error answer of MAX, a dropped socket)
        self.calls = []

    def me(self):
        return {"id": ME, "names": [{"name": "Анна"}]}

    async def get_message(self, chat_id, message_id):
        self.calls.append(("get_message", chat_id, message_id))
        await asyncio.sleep(self.delay)
        if "get_message" in self.errors:
            raise self.errors["get_message"]
        found = self.messages.get((chat_id, message_id))
        return {**found, "chat_id": chat_id} if found else None

    async def file_url(self, chat_id, message_id, file_id):
        self.calls.append(("file_url", chat_id, message_id, file_id))
        await asyncio.sleep(self.url_delay)
        if "file_url" in self.errors:
            raise self.errors["file_url"]
        return {"url": FILE_URL, "unsafe": self.unsafe}


class FakeFetch:
    """`media.fetch` without the network: the bytes per URL, or an error."""

    def __init__(self, files=None, error=None):
        self.files = files if files is not None else {PHOTO_URL: WEBP, FILE_URL: PDF}
        self.error = error
        self.delay = 0.0
        self.calls = []

    async def __call__(self, url, *, limit, timeout):
        self.calls.append(url)
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        data = self.files[url]
        if len(data) > limit:
            raise media.MediaError("too_big")
        return bytearray(data)


def run(coro):
    return asyncio.run(coro)


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "downloads"
        self.max = DownloadMax()
        self.fetch = FakeFetch()
        self.state = "ready"

    def tearDown(self):
        self.tmp.cleanup()

    def downloader(self, clock=lambda: NOW, **kwargs):
        conn = FakeConnection(self.max, state=self.state)
        return download.Downloader(conn, self.folder, fetch=self.fetch, clock=clock, **kwargs)

    def ask(self, args, **kwargs):
        return run(self.downloader(**kwargs).download(args))

    def files(self):
        return sorted(p.name for p in self.folder.iterdir()) if self.folder.exists() else []

    def assert_no_secrets(self, answer):
        text = json.dumps(answer, ensure_ascii=False)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    # -- what lands ------------------------------------------------------------------------
    def test_a_photo_lands_in_a_file_and_the_answer_gives_its_path(self):
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(answer["status"], "ok")
        path = Path(answer["path"])
        self.assertEqual(path.parent, self.folder)
        self.assertEqual(path.read_bytes(), WEBP)
        self.assertEqual(path.suffix, ".webp", "MAX serves photos as WebP: the extension says so")
        self.assertEqual((answer["kind"], answer["size"]), ("photo", len(WEBP)))
        self.assertLessEqual(set(answer), {"ok", "status", "path", "kind", "size", "name", "hint"})
        self.assert_no_secrets(answer)

    def test_a_file_lands_under_its_extension_and_the_answer_gives_its_name(self):
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(answer["status"], "ok")
        path = Path(answer["path"])
        self.assertEqual((path.parent, path.suffix, path.read_bytes()), (self.folder, ".pdf", PDF))
        self.assertEqual((answer["kind"], answer["name"], answer["size"]), ("document", NAME, len(PDF)))
        self.assertIn(("file_url", CHAT, MSG, 601), self.max.calls, "the link is asked of MAX right before")
        self.assert_no_secrets(answer)

    def test_a_hostile_file_name_never_leaves_the_folder_or_hides_its_extension(self):
        for name in ("../../.env", "..\\..\\x.pdf", "cv‮fdp.exe", "", None, "а" * 300 + ".pdf",
                     "line\nbreak.pdf", "/etc/passwd", "резюме.пдф", "cv.p df", "cv.pdf;rm -rf ~"):
            with self.subTest(name=name):
                for p in self.folder.glob("*"):
                    p.unlink()
                self.max.messages = {(CHAT, MSG): message(document(name=name))}
                answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
                self.assertEqual(answer["status"], "ok")
                path = Path(answer["path"])
                self.assertEqual(path.parent, self.folder)
                self.assertEqual(path.read_bytes(), PDF)
                shown = answer.get("name") or ""
                self.assertFalse(any(c in shown for c in "/\\\n"), shown)
                self.assertFalse(any(unicodedata.category(c)[0] == "C" for c in shown), repr(shown))
                self.assertLessEqual(len(shown), 120)
                self.assertTrue(all(c.isascii() and (c.isalnum() or c in "._-") for c in path.name), path.name)

    def test_a_forwarded_file_is_found_by_the_outer_message(self):
        inner = message(document(fid=777), mid=55, text="CV")
        self.max.messages = {(CHAT, MSG): message(link={"type": "FORWARD", "chat_id": 99, "message": inner},
                                                  text="")}
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(answer["status"], "ok")
        self.assertIn(("file_url", CHAT, MSG, 777), self.max.calls)
        self.assertEqual(Path(answer["path"]).read_bytes(), PDF)

    # -- what never lands ------------------------------------------------------------------
    def test_a_file_max_marks_unsafe_is_not_downloaded(self):
        for unsafe in (True, None):
            with self.subTest(unsafe=unsafe):
                self.max.unsafe = unsafe
                answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
                self.assertEqual(answer["status"], "unsafe")
                self.assertEqual(self.fetch.calls, [])
                self.assertEqual(self.files(), [])

    def test_a_file_over_the_limit_is_refused_before_its_link_is_asked(self):
        self.max.messages = {(CHAT, MSG): message(document(size=30 * 1024 * 1024))}
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(answer["status"], "too_big")
        self.assertNotIn("file_url", [c[0] for c in self.max.calls])
        self.assertEqual((self.fetch.calls, self.files()), ([], []))

    def test_a_photo_over_the_limit_is_cut_off_and_leaves_nothing(self):
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0}, limit=10)
        self.assertEqual(answer["status"], "too_big")
        self.assertEqual(self.files(), [])

    def test_unknown_message_attachment_or_kind_is_a_clear_answer_and_nothing_is_fetched(self):
        video = {"type": "VIDEO", "video_id": 9, "token": "SECRET-TOKEN"}
        voice = {"type": "AUDIO", "url": "https://cdn.example/v.ogg", "duration": 5000}
        self.max.messages = {(CHAT, MSG): message(video, voice, {"type": "STICKER"})}
        self.assertEqual(self.ask({"chat_id": CHAT, "message_id": 404, "index": 0})["status"], "message_not_found")
        self.assertEqual(self.ask({"chat_id": CHAT, "message_id": MSG, "index": 3})["status"],
                         "attachment_not_found")
        for index in (0, 1, 2):
            with self.subTest(index=index):
                answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": index})
                self.assertEqual(answer["status"], "unsupported_attachment")
                self.assert_no_secrets(answer)
        self.assertEqual((self.fetch.calls, self.files()), ([], []))

    # -- a broken download, a crash, a second ask ---------------------------------------------
    def test_a_broken_download_leaves_nothing_and_asking_again_gets_the_whole_file(self):
        self.fetch.error = media.MediaError("ClientPayloadError")
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(answer["status"], "not_fetched")
        self.assertEqual(self.files(), [])
        self.fetch.error = None
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(answer["status"], "ok")
        self.assertEqual(Path(answer["path"]).read_bytes(), PDF)

    def test_a_leftover_of_a_crash_is_never_taken_for_the_file(self):
        self.folder.mkdir()
        (self.folder / f"{CHAT}_{MSG}_1_601.pdf.1a2b3c4d.part").write_bytes(PDF[:10])  # named as since the review
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(answer["status"], "ok")
        self.assertEqual(self.fetch.calls, [FILE_URL], "the half file does not count")
        self.assertEqual(Path(answer["path"]).read_bytes(), PDF)

    def test_the_same_attachment_twice_is_one_file_and_one_download(self):
        first = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        second = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(first, second)
        self.assertEqual(self.fetch.calls, [FILE_URL])
        self.assertEqual(len(self.files()), 1)

    def test_downloads_older_than_a_day_are_removed_and_fresh_ones_stay(self):
        self.folder.mkdir()
        old, fresh, old_part = (self.folder / n for n in ("1_2_0.pdf", "1_3_0.pdf", "1_4_0.pdf.ab.part"))
        for path, age in ((old, 25 * 3600), (fresh, 3600), (old_part, 25 * 3600)):
            path.write_bytes(b"x")
            os.utime(path, (NOW - age, NOW - age))
        self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        names = self.files()
        self.assertNotIn(old.name, names)
        self.assertNotIn(old_part.name, names)
        self.assertIn(fresh.name, names)

    @unittest.skipUnless(POSIX, "file modes are POSIX; the sidecar runs on linux and macos")
    def test_downloads_of_other_people_are_the_owners_only(self):
        old_umask = os.umask(0o022)  # even when the umask of the sidecar is not the strict one
        try:
            answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        finally:
            os.umask(old_umask)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(Path(answer["path"]).stat().st_mode & 0o777, 0o600)

    # -- before MAX is asked ---------------------------------------------------------------
    def test_wrong_arguments_never_reach_max(self):
        for args in ({}, {"chat_id": CHAT, "message_id": MSG}, {"chat_id": "11", "message_id": MSG, "index": 0},
                     {"chat_id": CHAT, "message_id": True, "index": 0}, {"chat_id": CHAT, "message_id": MSG, "index": -1},
                     {"chat_id": CHAT, "message_id": 0, "index": 0}, {"chat_id": CHAT, "message_id": MSG, "index": 1.0}):
            with self.subTest(args=args):
                self.assertEqual(self.ask(args)["status"], "invalid_arguments")
        self.assertEqual(self.max.calls, [])

    def test_a_connection_that_is_not_ready_is_reported_and_max_is_not_asked(self):
        self.state = "reconnecting"
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(answer["status"], "reconnecting")
        self.assertEqual(self.max.calls, [])

    def test_a_silent_max_is_a_timeout_not_a_hang(self):
        self.max.delay = 5
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0}, timeout=0.05)
        self.assertEqual(answer["status"], "max_timeout")

    def test_the_log_has_no_link_token_or_file_name(self):
        records = []

        class Keep(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        keep, root = Keep(level=logging.DEBUG), logging.getLogger("max_messenger")
        root.addHandler(keep)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        try:
            self.fetch.error = media.MediaError("ClientConnectorError")
            self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
            self.fetch.error = None
            self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
            self.max.unsafe = True
            self.max.messages[(CHAT, 78)] = message(document(fid=602), mid=78)
            self.assertEqual(self.ask({"chat_id": CHAT, "message_id": 78, "index": 0})["status"], "unsafe")
        finally:
            root.removeHandler(keep)
            root.setLevel(old_level)
        self.assertTrue(records, "a download leaves a trace in the log")
        for line in records:
            for secret in (*SECRETS, "Резюме", "Иванова"):
                self.assertNotIn(secret, line)


    # -- found by the reviews of 0.7.0 (Codex, Fable 5.2, 03.12.2026) -------------------------

    def test_an_error_answer_of_max_is_a_clear_status_not_a_crash(self):
        # an ApiError of PyMax or a socket dropped mid-request must not become `internal_error` without a hint
        for request, index in (("get_message", 0), ("file_url", 1)):
            with self.subTest(request=request):
                self.max.errors = {request: RuntimeError("SECRET-TOKEN in the error text")}
                answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": index})
                self.assertEqual(answer["status"], "not_fetched")
                self.assertIn("hint", answer)
                self.assert_no_secrets(answer)
        self.assertEqual((self.fetch.calls, self.files()), ([], []))

    def test_a_hanging_file_link_or_cdn_is_a_timeout_not_a_hang(self):
        self.max.url_delay = 5
        self.assertEqual(self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1}, timeout=0.05)["status"],
                         "max_timeout")
        self.max.url_delay, self.fetch.delay = 0.0, 30
        answer = run(asyncio.wait_for(self.downloader(fetch_timeout=0.05).download(
            {"chat_id": CHAT, "message_id": MSG, "index": 1}), timeout=10))
        self.assertEqual(answer["status"], "not_fetched")
        self.assertEqual(self.files(), [])

    def test_a_file_named_like_a_leftover_is_kept_like_any_other(self):
        self.max.messages = {(CHAT, MSG): message(document(name="archive.part"))}
        first = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        second = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(first["path"], second["path"])
        self.assertEqual(self.fetch.calls, [FILE_URL], "a finished file is never taken for a leftover")

    def test_a_reversed_name_keeps_its_real_extension(self):
        self.max.messages = {(CHAT, MSG): message(document(name="cv‮fdp.exe"))}  # shows as "cvexe.pdf"
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(Path(answer["path"]).suffix, ".exe")
        self.assertEqual(answer["name"], "cvfdp.exe")

    def test_a_write_cut_before_the_rename_leaves_no_file(self):
        # a full disk on the server: the answer says so, and nothing looks finished
        real_replace = download.os.replace

        def full_disk(src, dst):
            raise OSError(28, "No space left on device")

        download.os.replace = full_disk
        try:
            answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        finally:
            download.os.replace = real_replace
        self.assertEqual(answer["status"], "not_saved")
        self.assertEqual(self.files(), [])

    def test_a_file_max_marks_unsafe_later_is_no_longer_handed_out(self):
        self.assertEqual(self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})["status"], "ok")
        self.max.unsafe = True
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(answer["status"], "unsafe")
        self.assertEqual(self.files(), [], "the copy of a file now marked dangerous is removed")

    def test_another_file_at_the_same_place_is_downloaded_anew(self):
        # the message was edited: the attachment at this index is another file now
        self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        other = b"%PDF-1.7 another CV"
        self.fetch.files[FILE_URL] = other
        self.max.messages = {(CHAT, MSG): message(photo(), document(fid=602, size=len(other)))}
        answer = self.ask({"chat_id": CHAT, "message_id": MSG, "index": 1})
        self.assertEqual(Path(answer["path"]).read_bytes(), other)

    def test_old_downloads_go_even_while_max_is_away(self):
        self.folder.mkdir()
        old = self.folder / "1_2_0_9.pdf"
        old.write_bytes(b"x")
        os.utime(old, (NOW - 25 * 3600, NOW - 25 * 3600))
        self.state = "reconnecting"
        self.ask({"chat_id": CHAT, "message_id": MSG, "index": 0})
        self.assertEqual(self.files(), [])

    def test_a_file_asked_again_is_kept_another_day(self):
        args = {"chat_id": CHAT, "message_id": MSG, "index": 1}
        path = Path(self.ask(args)["path"])
        os.utime(path, (NOW, NOW))
        later = NOW + 20 * 3600
        run(self.downloader(clock=lambda: later).download(args))
        run(self.downloader(clock=lambda: NOW + 30 * 3600).download({"chat_id": CHAT, "message_id": MSG, "index": 0}))
        self.assertTrue(path.exists(), "asked 10 hours ago: still there")


if __name__ == "__main__":
    unittest.main()
