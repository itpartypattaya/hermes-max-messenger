"""Sign in by QR and sign out. Run by `hermes max-messenger login|logout` in a person's terminal:

    <venv>/bin/python -m sidecar.account login|logout <data dir>

Both hold the sidecar lock, so they never run beside a live sidecar (two clients on one session).
`login` never replaces a session: `logout` first. `logout` removes the session from this machine
even when MAX cannot be reached, and says whether MAX confirmed it.
"""
import asyncio
import logging
import os
import sys
from pathlib import Path

from . import files, lifecycle, log

logger = logging.getLogger("max_messenger.sidecar.account")
EXIT = {"signed_in": 0, "logged_out": 0, "removed_locally": 0, "no_session": 0,
        "session_exists": 1, "sidecar_running": 3}
MESSAGES = {
    "signed_in": "Signed in. Start the sidecar: `hermes max-messenger start`.",
    "session_exists": "A saved session already exists. If MAX no longer takes it (`auth_required`), run "
                      "`hermes max-messenger logout` first, then `hermes max-messenger login` again.",
    "sidecar_running": "The sidecar is running. Run `hermes max-messenger stop` first.",
    "logged_out": "MAX confirmed the end of the session; it is removed from this machine.",
    "removed_locally": "The session is removed from this machine, but MAX did not confirm its end. "
                       "Check the list of devices in the MAX app settings and end it there.",
    "no_session": "There is no saved session on this machine.",
}


async def login(data_dir, *, qr_login=None) -> str:
    qr_login = qr_login or _pymax_qr_login
    data_dir = Path(data_dir)
    try:
        with lifecycle.hold_lock(data_dir):
            session_dir = data_dir / "session"
            session_dir.mkdir(mode=0o700, exist_ok=True)
            os.chmod(session_dir, 0o700)
            if (session_dir / "session.db").exists():
                return "session_exists"
            try:
                account_id = await qr_login(session_dir)
                if type(account_id) is not int:  # noqa: E721
                    raise RuntimeError("MAX returned no account id")
            except BaseException:
                files.clear_dir(session_dir)  # it was empty before this attempt
                raise
            files.write_private_json(data_dir / "account.json", {"account_id": account_id})
            for path in session_dir.iterdir():
                os.chmod(path, 0o600)
            return "signed_in"
    except lifecycle.Busy:
        return "sidecar_running"


async def logout(data_dir, *, server_logout=None) -> str:
    server_logout = server_logout or _pymax_server_logout
    data_dir = Path(data_dir)
    try:
        with lifecycle.hold_lock(data_dir):
            session_dir = data_dir / "session"
            confirmed = None
            if (session_dir / "session.db").exists():
                try:
                    confirmed = await server_logout(session_dir) is True
                except Exception as exc:  # no network, session already revoked: removed here anyway
                    logger.warning("server logout failed: %s", type(exc).__name__)
                    confirmed = False
            files.clear_dir(session_dir)
            (data_dir / "account.json").unlink(missing_ok=True)
            if confirmed is None:
                return "no_session"
            return "logged_out" if confirmed else "removed_locally"
    except lifecycle.Busy:
        return "sidecar_running"


async def _pymax_qr_login(session_dir: Path) -> int:
    from pymax import ConsolePasswordProvider, ConsoleQrHandler, ExtraConfig, QrAuthFlow, WebClient

    client = WebClient(
        session_name="session.db",
        work_dir=str(session_dir),
        extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
        auth_flow=QrAuthFlow(ConsoleQrHandler(), ConsolePasswordProvider()),
    )
    print("Scan this QR code with the MAX app on the phone of the account owner.\n", flush=True)
    try:
        await client.connect()
        return client.me.contact.id if client.me is not None else None
    finally:
        await client.close()


async def _pymax_server_logout(session_dir: Path) -> bool:
    from pymax import ExtraConfig, WebClient

    from .max_adapter import SESSION_NAME, _RestoreOnly

    client = WebClient(
        session_name=SESSION_NAME,
        work_dir=str(session_dir),
        extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
        auth_flow=_RestoreOnly(),
    )
    try:
        await asyncio.wait_for(client.connect(), timeout=60)
        return await asyncio.wait_for(client.logout(), timeout=30)
    finally:
        await client.close()


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] not in ("login", "logout"):
        print("usage: python -m sidecar.account login|logout <data dir>")
        return 2
    os.umask(0o077)
    log.configure()
    data_dir = Path(argv[1]).expanduser().resolve()
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = asyncio.run((login if argv[0] == "login" else logout)(data_dir))
    print(MESSAGES[result])
    return EXIT[result]


if __name__ == "__main__":
    sys.exit(main())
