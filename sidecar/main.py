"""Entry point of the sidecar: `<venv>/bin/python -m sidecar.main <data dir>` from the plugin dir.

The data dir is the plugin's (`<hermes home>/plugin-data/max-messenger/`):
- `session/session.db` (+ `-wal`, `-shm`): the PyMax session, made by `hermes max-messenger login`;
- `account.json`: `{"account_id": ...}`, written by `login`; a restored session of another account
  is refused;
- `journal.jsonl`: the send journal (`send.py`); `bridge.db` (+ `-wal`, `-shm`): what the bridge
  posted (`links.py`); `voice-tmp/`: one folder per running voice summary (`voice_summary.py`);
  `downloads/`: attachments the agent downloaded, kept a day (`download.py`, 0.7.0);
  `sidecar.sock`, `sidecar.lock`.
Everything is the owner's only: the dir 0700, files 0600 (PyMax does not set modes itself).
Exit codes: 0 stopped or already running, 75 lock timeout (systemd retries), 1 other failure.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from . import bridge, download, journal, lifecycle, links, log, protocol, read, send, session, story, voice_out

logger = logging.getLogger("max_messenger.sidecar.main")


PRIVATE_FILES = ("account.json", "journal.jsonl", "bridge.db", "bridge.db-wal", "bridge.db-shm")


def _tighten(data_dir: Path):
    """Owner-only modes on the sidecar's own files; new ones get them from the umask.

    Only these: the data dir also holds the venv, whose interpreter and scripts must stay executable.
    """
    os.chmod(data_dir, 0o700)
    session_dir = data_dir / "session"
    if session_dir.is_dir() and not session_dir.is_symlink():
        os.chmod(session_dir, 0o700)
        for path in session_dir.iterdir():
            if path.is_file() and not path.is_symlink():
                os.chmod(path, 0o600)
    for name in PRIVATE_FILES:
        path = data_dir / name
        if path.is_file() and not path.is_symlink():
            os.chmod(path, 0o600)


def _expected_account(data_dir: Path):
    try:
        value = json.loads((data_dir / "account.json").read_text(encoding="utf-8"))["account_id"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None
    return value if type(value) is int else None  # noqa: E721


def make_dispatcher(data_dir: Path):
    session_dir = data_dir / "session"

    def adapter_factory(**callbacks):
        from .max_adapter import MaxAdapter  # PyMax is imported only when a session is restored
        return MaxAdapter(session_dir, **callbacks)

    sends = journal.Journal(data_dir / "journal.jsonl")
    recovered = sends.recover()
    if recovered:
        logger.warning("journal: %d sends closed after a restart", len(recovered))
    def telegram_factory(token):
        from .telegram import Telegram  # aiohttp comes with the venv
        return Telegram(token)

    conn = session.Connection(adapter_factory,
                              session_file=session_dir / "session.db",
                              expected_account_id=_expected_account(data_dir),
                              on_message=lambda message: incoming.on_message(message),
                              on_change=lambda event: incoming.on_change(event),
                              on_ready=lambda: incoming.on_ready(),
                              on_down=lambda: incoming.on_down())
    incoming = bridge.Bridge(conn, links.Links(data_dir / "bridge.db"), telegram_factory=telegram_factory,
                             journal=sends, notices=[sends.last(key) for key in recovered],
                             voice_dir=data_dir / "voice-tmp", voice_out=voice_out.convert)
    background = set()

    def spawn(coro):
        task = asyncio.get_running_loop().create_task(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    async def status(args):
        state = conn.status()
        return {"status": state["state"], **state, "pid": os.getpid(), "bridge": incoming.state()}

    async def reconnect(args):
        spawn(conn.reconnect())  # the restore-only cycle may outlive the request deadline
        await asyncio.sleep(0)  # let it begin, so the answer already says `reconnecting`
        return await status(args)

    reader = read.Reader(conn)
    stories = story.Stories(data_dir / "stories")
    stories.clean()  # pictures of other drafts do not outlive a day because nobody drafts again
    sender = send.Sender(conn, sends, stories=stories)
    downloader = download.Downloader(conn, data_dir / "downloads")
    downloader.clean()  # files of other people do not outlive a day because nobody downloads again

    async def close():
        for task in list(background):
            task.cancel()
        await incoming.close()
        await conn.close()

    spawn(conn.start())
    return protocol.Dispatcher({"status": status, "reconnect": reconnect, "me": reader.me,
                                "chats": reader.chats, "history": reader.history, "download": downloader.download,
                                "prepare": sender.prepare, "prepare_forward": sender.prepare_forward,
                                "prepare_story": sender.prepare_story,
                                "send": sender.send, "cancel": sender.cancel,
                                "outcome": sender.outcome, "bridge_configure": incoming.configure,
                                "bridge_configure_dm": incoming.configure_dm, "bridge_say": incoming.say,
                                "bridge_reply": incoming.reply, "bridge_command": incoming.command},
                              on_close=close)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sidecar.main")
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("--ready-timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    os.umask(0o077)
    log.configure()
    data_dir = args.data_dir.expanduser().resolve()
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _tighten(data_dir)
    try:
        result = lifecycle.run(data_dir, lambda: make_dispatcher(data_dir), ready_timeout=args.ready_timeout)
    except protocol.SocketPathTooLong:
        result = "socket_path_too_long"
    logger.info("result %s", result)
    return lifecycle.exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
