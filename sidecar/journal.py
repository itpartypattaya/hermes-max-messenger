"""Send journal: one JSON line per state change of a send, on disk before the sidecar acts on it.

It holds keys, states, times and ids, never a message text, a name or a phone number. After a crash
`recover()` turns every send that may have reached MAX into `unknown` (never repeated on its own)
and every bridge reply that was accepted but not started into `failed_before_send`.

0.8.0: `!удалить` writes the deletion of a bridge reply under the reply's own key: `deleting` before MAX is
asked, then `deleted` (read back: gone) or `delete_unverified` (MAX still has it, or could not be asked); a
deletion cut by a restart becomes `delete_unverified`, never `deleted`.
"""
import json
import os
import re
import time
from pathlib import Path

STATES = {
    "prepared", "superseded", "expired", "cancelled",           # a draft that never started
    "accepted",                                                 # a bridge reply queued to send
    "started", "sent", "sent_verified", "sent_unverified", "unknown", "failed_before_send",
    "deleting", "deleted", "delete_unverified",                 # `!удалить` on a bridge reply (0.8.0)
}
# What a state left without an outcome means after a restart.
RECOVERY = {
    "prepared": "expired",
    "accepted": "failed_before_send",
    "started": "unknown",
    "sent": "sent_unverified",
    "deleting": "delete_unverified",
}
ID_FIELDS = {"chat_id", "max_message_id", "tg_chat_id", "tg_message_id", "thread_id"}
CODE_FIELDS = {"source", "reason"}
SOURCES = {"tool", "bridge"}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
_O_BINARY = getattr(os, "O_BINARY", 0)  # no newline translation on Windows, where tests also run


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self._last = {}
        self._torn_tail = False
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            data = b""
        else:
            if os.name == "posix":
                os.chmod(self.path, 0o600)
        # A write cut by a crash leaves a line without its newline; the next write starts a new line.
        self._torn_tail = bool(data) and not data.endswith(b"\n")
        for line in data.split(b"\n"):
            try:
                rec = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue  # empty or torn line
            if isinstance(rec, dict) and isinstance(rec.get("key"), str) and rec.get("state") in STATES:
                self._last[rec["key"]] = rec

    def last(self, key: str):
        rec = self._last.get(key)
        return dict(rec) if rec is not None else None

    def records(self) -> list:
        """The last record of every key."""
        return [dict(rec) for rec in self._last.values()]

    def record(self, key: str, state: str, **fields) -> dict:
        if not isinstance(key, str) or not 0 < len(key) <= 128:
            raise ValueError("key")
        if state not in STATES:
            raise ValueError(f"state {state!r}")
        for name, value in fields.items():
            if name in ID_FIELDS:
                if type(value) is not int:  # noqa: E721 - bool is not an id
                    raise ValueError(f"{name} must be an int")
            elif name in CODE_FIELDS:
                if not isinstance(value, str) or not _CODE.match(value):
                    raise ValueError(f"{name} must be a short code")
                if name == "source" and value not in SOURCES:
                    raise ValueError(f"source {value!r}")
            else:
                raise ValueError(f"field {name!r} is not allowed in the journal")
        rec = {"key": key, "state": state, "time": time.time(), **fields}
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if self._torn_tail:
            line = b"\n" + line
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _O_BINARY, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._torn_tail = False
        self._last[key] = rec
        return dict(rec)

    def recover(self) -> dict:
        """Close every send left without an outcome; returns {key: new state}. Run once at start."""
        changed = {}
        for key, rec in list(self._last.items()):
            new_state = RECOVERY.get(rec["state"])
            if new_state is None:
                continue
            kept = {k: v for k, v in rec.items() if k in ID_FIELDS or k == "source"}
            self.record(key, new_state, reason="restart", **kept)
            changed[key] = new_state
        return changed
