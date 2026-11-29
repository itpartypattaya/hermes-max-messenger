"""Spike: sign in to MAX once by QR code and save the session. Throwaway, not the sidecar.

Run it yourself in a terminal, with the sidecar venv interpreter:
    <data_dir>/venv/bin/python spike/login.py <data_dir>

The QR code and the 2FA prompt appear only in this terminal. Nothing is logged or sent anywhere.
It refuses to run if a session already exists (no silent second login).
"""
import asyncio
import json
import os
import sys
from pathlib import Path

from pymax import ConsolePasswordProvider, ConsoleQrHandler, ExtraConfig, QrAuthFlow, WebClient


async def main(data_dir: Path) -> int:
    os.umask(0o077)
    session_dir = data_dir / "session"
    session_dir.mkdir(mode=0o700, exist_ok=True)
    if (session_dir / "session.db").exists():
        print("A saved session already exists. Run logout first; not signing in again.")
        return 1

    client = WebClient(
        session_name="session.db",
        work_dir=str(session_dir),
        extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
        auth_flow=QrAuthFlow(ConsoleQrHandler(), ConsolePasswordProvider()),
    )
    print("Scan this QR code with the MAX app on the phone of the account owner.\n")
    try:
        await client.connect()
        if client.me is None:
            print("Signed in, but MAX returned no profile. Nothing saved as the expected account.")
            return 1
        account_id = client.me.contact.id
        (data_dir / "account.json").write_text(json.dumps({"account_id": account_id}), encoding="utf-8")
        print(f"\nOK: signed in, account id {account_id}. The session is saved; you can close this terminal.")
        return 0
    finally:
        await client.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(asyncio.run(main(Path(sys.argv[1]).expanduser())))
