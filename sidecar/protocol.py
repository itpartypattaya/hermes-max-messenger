"""Wire protocol between the plugin and the sidecar. Stdlib only: both ends load this file.

One message is one line of UTF-8 JSON, at most `MAX_LINE` bytes with its newline.
Request: `{proto, id, op, deadline, args}`, `deadline` is an absolute `time.time()`.
Response: `{proto, id, ok, status, ...}`. A request past its deadline is never executed: the
caller has already been told "timed out", and a send must not go out after that.
"""
import inspect
import json
import os
import secrets
import socket
import stat
import sys
import time
from pathlib import Path

PROTO = 1
MAX_LINE = 64 * 1024
SOCKET_NAME = "sidecar.sock"
# sun_path is 108 bytes on Linux and 104 on macOS, the terminating NUL included.
MAX_SOCKET_PATH = 103 if sys.platform == "darwin" else 107

HINTS = {
    "sidecar_down": "The sidecar is not running. Start it with `hermes max-messenger start`.",
    "sidecar_timeout": "The sidecar did not answer in time. Check `hermes max-messenger status`.",
    "sidecar_lost": "The sidecar closed the connection before answering; the outcome is unknown. "
                    "Check `hermes max-messenger status`.",
    "sidecar_incompatible": "The plugin and the sidecar are different versions. Run "
                            "`hermes max-messenger stop`, then `hermes max-messenger start`.",
    "socket_not_owned": "The sidecar socket belongs to another user; it is not used.",
    "socket_path_too_long": "The Hermes profile path is too long for a unix socket. "
                            "Use a shorter HERMES_HOME.",
    "request_too_large": "The request is over 64 KB.",
}


class BadRequest(ValueError):
    """A line that is not one JSON object within the size limit."""


class TooLarge(ValueError):
    """A message that does not fit in one line of `MAX_LINE` bytes."""


class SocketPathTooLong(OSError):
    """The socket path does not fit in sun_path."""


def encode(message: dict) -> bytes:
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(line) > MAX_LINE:
        raise TooLarge(f"{len(line)} bytes")
    return line


def decode(line: bytes) -> dict:
    if len(line) > MAX_LINE:
        raise BadRequest("line over the limit")
    if not line.endswith(b"\n"):
        raise BadRequest("no newline: the line was cut")
    try:
        message = json.loads(line[:-1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadRequest("not JSON") from None
    if not isinstance(message, dict):
        raise BadRequest("not an object")
    return message


def request(op: str, args: dict, *, timeout: float, clock=time.time) -> dict:
    return {"proto": PROTO, "id": secrets.token_hex(8), "op": op,
            "deadline": clock() + timeout, "args": args}


def failure(status: str, rid=None, **fields) -> dict:
    out = {"proto": PROTO, "id": rid, "ok": False, "status": status}
    if status in HINTS:
        out["hint"] = HINTS[status]
    out.update(fields)
    return out


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class Dispatcher:
    """Turns a decoded request into a response. Handlers are `async def handler(args) -> dict`."""

    def __init__(self, handlers: dict, *, clock=time.time, on_close=None):
        self._handlers = {**handlers, "ping": self._ping}
        self._clock = clock
        self._on_close = on_close

    @staticmethod
    async def _ping(args):
        return {"status": "pong", "pid": os.getpid()}

    async def handle(self, req: dict) -> dict:
        rid = req.get("id") if isinstance(req.get("id"), str) else None
        proto = req.get("proto")
        if type(proto) is not int or proto != PROTO:  # noqa: E721 - True == 1 must not pass
            return failure("sidecar_incompatible", rid)
        op, args, deadline = req.get("op"), req.get("args"), req.get("deadline")
        if rid is None or not isinstance(op, str) or not isinstance(args, dict) or not _is_number(deadline):
            return failure("bad_request", rid)
        if self._clock() >= deadline:
            return failure("expired", rid)
        handler = self._handlers.get(op)
        if handler is None:
            return failure("unknown_op", rid)
        try:
            result = await handler(args)
        except Exception as exc:  # the text may carry a token or a message: only the type is kept
            return failure("internal_error", rid, error_type=type(exc).__name__)
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            return failure("internal_error", rid, error_type="bad_handler_result")
        ok = result.pop("ok", True) is True
        return {**result, "proto": PROTO, "id": rid, "ok": ok}

    async def aclose(self):
        if self._on_close is not None:
            result = self._on_close()
            if inspect.isawaitable(result):
                await result


def socket_path_fits(path) -> bool:
    return len(os.fsencode(str(path))) <= MAX_SOCKET_PATH


def check_socket_path(path) -> None:
    if not socket_path_fits(path):
        raise SocketPathTooLong(f"{len(os.fsencode(str(path)))} bytes, limit {MAX_SOCKET_PATH}")


def call(socket_path, op: str, args: dict, timeout: float) -> dict:
    """One request to the sidecar. Never raises and never waits longer than `timeout`.

    Statuses of its own: `sidecar_down` (no socket, nobody listening: the request did not run),
    `sidecar_timeout` / `sidecar_lost` (it may have run), `socket_not_owned`,
    `sidecar_incompatible`, `socket_path_too_long`, `request_too_large`.
    """
    path = Path(socket_path)
    if not socket_path_fits(path):
        return failure("socket_path_too_long")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return failure("sidecar_down")
    if not stat.S_ISSOCK(st.st_mode):
        return failure("sidecar_down")
    if st.st_uid != os.getuid():
        return failure("socket_not_owned")
    req = request(op, args, timeout=timeout)
    try:
        line = encode(req)
    except TooLarge:
        return failure("request_too_large")
    end = time.monotonic() + timeout
    buf = bytearray()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        try:
            sock.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return failure("sidecar_down")
        sock.sendall(line)
        while not buf.endswith(b"\n"):
            remaining = end - time.monotonic()
            if remaining <= 0:
                return failure("sidecar_timeout")
            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                return failure("sidecar_lost")
            buf += chunk
            if len(buf) > MAX_LINE:
                return failure("sidecar_incompatible")
    except socket.timeout:
        return failure("sidecar_timeout")
    except OSError:  # reset or broken pipe after connecting: the request may have run
        return failure("sidecar_lost")
    finally:
        sock.close()
    try:
        resp = decode(bytes(buf))
    except BadRequest:
        return failure("sidecar_incompatible")
    if resp.get("id") != req["id"] and resp.get("status") != "sidecar_incompatible":
        return failure("sidecar_incompatible")
    if resp.get("status") == "unknown_op":  # a sidecar of another version, left running over an update of the plugin
        return failure("sidecar_incompatible")
    if resp.get("status") in HINTS and "hint" not in resp:
        resp["hint"] = HINTS[resp["status"]]
    return resp
