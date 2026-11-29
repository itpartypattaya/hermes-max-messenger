"""Spike: restore the saved MAX session (never QR) and report what reading looks like.

    <data_dir>/venv/bin/python spike/read_check.py <data_dir> [listen_seconds]

Prints counts and field names only: no message texts, no names, no titles, no phone numbers.
"""
import asyncio
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

from pymax import ExtraConfig, WebClient
from pymax.auth.models import AuthResult


class RestoreOnly:
    """AuthFlow that never signs in: PyMax calls it only when no saved session exists."""

    async def authenticate(self, app) -> AuthResult:
        raise RuntimeError("auth_required: no saved session, run the login script yourself")


def rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024, 1)
    return -1.0


async def main(data_dir: Path, listen: int) -> int:
    os.umask(0o077)
    session_dir = data_dir / "session"
    if not (session_dir / "session.db").exists():
        print(json.dumps({"status": "auth_required"}))
        return 1
    expected = json.loads((data_dir / "account.json").read_text(encoding="utf-8"))["account_id"]

    client = WebClient(
        session_name="session.db",
        work_dir=str(session_dir),
        extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
        auth_flow=RestoreOnly(),
    )
    incoming = Counter()

    @client.on_message()
    async def _count(message, *args):
        incoming["total"] += 1
        incoming["with_text"] += bool(message.text)
        incoming["with_attaches"] += bool(message.attaches)

    report = {}
    t0 = time.monotonic()
    try:
        await client.connect()
        report["restore_seconds"] = round(time.monotonic() - t0, 1)
        report["account_matches"] = client.me is not None and client.me.contact.id == expected
        report["chats_in_login_sync"] = len(client.chats or [])

        chats = await client.fetch_chats()
        report["fetch_chats_count"] = len(chats)
        report["fetch_chats_types"] = dict(Counter(str(getattr(c.type, "value", c.type)) for c in chats))
        report["chat_fields_set"] = sorted({k for c in chats for k, v in c.model_dump().items() if v})

        dialog = next((c for c in chats if str(getattr(c.type, "value", c.type)) == "DIALOG"), None)
        if dialog is not None:
            history = await client.fetch_history(dialog.id, backward=30)
            report["history_count"] = len(history)
            report["history_from_me"] = sum(m.sender == expected for m in history)
            report["history_attach_types"] = dict(Counter(
                str(getattr(a, "type", type(a).__name__)) for m in history for a in m.attaches))
            report["history_with_elements"] = sum(bool(m.elements) for m in history)
            report["message_fields_set"] = sorted({k for m in history for k, v in m.model_dump().items() if v})
            if len(history) >= 2:
                report["history_newest_first"] = history[0].time >= history[-1].time

        if listen > 0:
            await asyncio.sleep(listen)
        report["incoming_while_listening"] = dict(incoming)
        report["rss_mb"] = rss_mb()
        report["threads"] = len(os.listdir("/proc/self/task"))
    finally:
        await client.close()
    report["session_files"] = sorted(
        f"{p.name} {oct(p.stat().st_mode & 0o777)}" for p in session_dir.iterdir())
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        sys.exit(2)
    listen_seconds = int(sys.argv[2]) if len(sys.argv) == 3 else 0
    sys.exit(asyncio.run(main(Path(sys.argv[1]).expanduser(), listen_seconds)))
