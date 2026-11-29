"""One sidecar per Hermes profile. POSIX only.

Start: take `flock` on `<data dir>/sidecar.lock` → under it remove a socket left by `kill -9` →
listen. A start that finds the lock held waits for the owner to answer `ping`
(`already_running`, exit 0) or for the lock to free up (the owner died before it was ready); after
`ready_timeout` it gives up with `lock_timeout` and a non-zero exit, so systemd sees the failure.
SIGTERM / SIGINT stop it cleanly and remove the socket.
"""
import asyncio
import contextlib
import fcntl
import inspect
import os
import signal
import time
from pathlib import Path

from . import ipc, protocol

LOCK_NAME = "sidecar.lock"
EXIT_CODES = {"stopped": 0, "already_running": 0, "lock_timeout": 75}  # 75: EX_TEMPFAIL


def exit_code(result: str) -> int:
    return EXIT_CODES.get(result, 1)


def _try_lock(fd) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


class Busy(Exception):
    """The sidecar of this profile holds the lock (or another login / logout runs)."""


@contextlib.contextmanager
def hold_lock(data_dir):
    """The sidecar lock without serving: `login` and `logout` must not run beside a live sidecar."""
    fd = os.open(Path(data_dir) / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            raise Busy()
        yield
    finally:
        os.close(fd)


def run(data_dir, make_dispatcher, *, ready_timeout: float = 10.0, poll: float = 0.05) -> str:
    """Run the sidecar until a signal; returns `stopped`, `already_running` or `lock_timeout`.

    `make_dispatcher()` is called inside the event loop once the socket path is ours; it returns a
    `protocol.Dispatcher` (or an awaitable of one) whose `aclose()` runs at stop.
    """
    data_dir = Path(data_dir)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)
    socket_path = data_dir / protocol.SOCKET_NAME
    protocol.check_socket_path(socket_path)

    fd = os.open(data_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            deadline = time.monotonic() + ready_timeout
            while True:
                if protocol.call(socket_path, "ping", {}, timeout=min(1.0, ready_timeout)).get("status") == "pong":
                    return "already_running"
                if _try_lock(fd):
                    break  # the owner died before it became ready: this start takes over
                if time.monotonic() >= deadline:
                    return "lock_timeout"
                time.sleep(poll)
        # The lock is ours: whatever socket file is there belongs to a dead sidecar.
        socket_path.unlink(missing_ok=True)
        return asyncio.run(_serve(socket_path, make_dispatcher))
    finally:
        os.close(fd)  # releases the lock


async def _serve(socket_path: Path, make_dispatcher) -> str:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    dispatcher = make_dispatcher()
    if inspect.isawaitable(dispatcher):
        dispatcher = await dispatcher
    server = await ipc.serve(socket_path, dispatcher)
    try:
        await stop.wait()
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)
        await dispatcher.aclose()
    return "stopped"
