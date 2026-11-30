"""The bridge's memory, `bridge.db` (SQLite) in the data dir.

- `seen`: every MAX message the bridge has handled (posted, or counted in a summary), with the
  Telegram message it became, if any. A row is written only after Telegram took the post, so a
  crash in between means the message is posted again, never lost. A reply in the topic finds its
  MAX message here (`lookup`). Rows older than 90 days are dropped on open.
- `state`: when the bridge was turned on for its topic (`enabled_at`, MAX milliseconds), so turning
  it on does not post the archive.
Ids and times only: no text, no names.
"""
import os
import sqlite3
import time
from pathlib import Path

KEEP_SECONDS = 90 * 24 * 3600


class Links:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self._clock = clock
        self._db = sqlite3.connect(str(self.path), timeout=2.0, isolation_level=None)
        if os.name == "posix":
            os.chmod(self.path, 0o600)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS seen (max_chat_id INTEGER NOT NULL, "
                         "max_message_id INTEGER NOT NULL, time_ms INTEGER NOT NULL, tg_chat_id INTEGER, "
                         "tg_message_id INTEGER, created REAL NOT NULL, "
                         "PRIMARY KEY (max_chat_id, max_message_id))")
        self._db.execute("CREATE INDEX IF NOT EXISTS seen_tg ON seen (tg_chat_id, tg_message_id)")
        self._db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._db.execute("DELETE FROM seen WHERE created < ?", (self._clock() - KEEP_SECONDS,))

    def seen(self, max_chat_id: int, max_message_id: int) -> bool:
        row = self._db.execute("SELECT 1 FROM seen WHERE max_chat_id = ? AND max_message_id = ?",
                               (max_chat_id, max_message_id)).fetchone()
        return row is not None

    def last_time(self, max_chat_id: int):
        """MAX time of the newest handled message of the chat, or None."""
        return self._db.execute("SELECT max(time_ms) FROM seen WHERE max_chat_id = ?",
                                (max_chat_id,)).fetchone()[0]

    def mark(self, max_chat_id: int, max_message_id: int, time_ms: int, *, tg_chat_id=None, tg_message_id=None):
        self._db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?, ?, ?, ?, ?)",
                         (max_chat_id, max_message_id, time_ms, tg_chat_id, tg_message_id, self._clock()))

    def lookup(self, tg_chat_id: int, tg_message_id: int):
        row = self._db.execute("SELECT max_chat_id, max_message_id FROM seen WHERE tg_chat_id = ? "
                               "AND tg_message_id = ? AND created >= ?",
                               (tg_chat_id, tg_message_id, self._clock() - KEEP_SECONDS)).fetchone()
        return {"max_chat_id": row[0], "max_message_id": row[1]} if row else None

    def get(self, key: str):
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str):
        self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))

    def close(self):
        self._db.close()
