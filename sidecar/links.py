"""The bridge's memory, `bridge.db` (SQLite) in the data dir.

- `seen`: every MAX message the bridge has handled (posted, counted in a summary, or left out because
  its sender is hidden), with its sender and the Telegram message it became, if any. A row is written
  only after Telegram took the post, so a crash in between means the message is posted again, never
  lost. A reply in the topic finds its MAX message here (`lookup`).
- `posts`: the other posts of the bot in the topic (gap note, summary, answers), with the MAX sender
  an answer is about, so a reply to any post of the bot is known as one and `!вернуть` works on the
  answer to `!скрыть`.
- `hidden`: MAX users whose messages stay out of the topic (`!скрыть`).
- `commands`: Telegram messages already taken as a command, so a second delivery changes nothing.
- `state`: when the bridge was turned on for its topic (`enabled_at`, MAX milliseconds), so turning
  it on does not post the archive.
Rows of `seen`, `posts` and `commands` older than 90 days are dropped on open. Ids and times only:
no text, no names, no numbers.

A `bridge.db` of 0.3.0 has `seen` without `max_sender_id`: the column is added on open, old rows
keep NULL there (their sender is asked from MAX when it is needed).

The bridge hook in the gateway reads the same file with `find()` / `find_target()`: a short lookup
that never creates the database and never writes to it.
"""
import os
import sqlite3
import time
from pathlib import Path

KEEP_SECONDS = 90 * 24 * 3600
_LOOKUP = ("SELECT max_chat_id, max_message_id FROM seen WHERE tg_chat_id = ? AND tg_message_id = ? "
           "AND created >= ?")
_POST = "SELECT max_sender_id FROM posts WHERE tg_chat_id = ? AND tg_message_id = ? AND created >= ?"


def _lookup(db, tg_chat_id, tg_message_id, now):
    row = db.execute(_LOOKUP, (tg_chat_id, tg_message_id, now - KEEP_SECONDS)).fetchone()
    return {"max_chat_id": row[0], "max_message_id": row[1]} if row else None


def _open_read(path, timeout):
    return sqlite3.connect(f"{Path(path).as_uri()}?mode=rw", uri=True, timeout=timeout)


def find(path, tg_chat_id: int, tg_message_id: int, *, timeout: float = 0.5):
    """The MAX message a Telegram post of the bridge stands for, or None. No database yet: None.

    Raises `sqlite3.Error` when the file cannot be read: the caller decides what that means.
    """
    if not Path(path).exists():
        return None
    db = _open_read(path, timeout)
    try:
        return _lookup(db, tg_chat_id, tg_message_id, time.time())
    finally:
        db.close()


def find_target(path, tg_chat_id: int, tg_message_id: int, *, timeout: float = 0.5):
    """What a Telegram message of the topic is to the bridge: `{"kind": "message", ...}` for a bridge
    post of a MAX message, `{"kind": "post"}` for another post of the bot, None otherwise (also with
    no database yet). A database of 0.3.0, not yet opened by the new sidecar, has no `posts`.

    Raises `sqlite3.Error` when the file cannot be read: the caller decides what that means.
    """
    if not Path(path).exists():
        return None
    db = _open_read(path, timeout)
    try:
        now = time.time()
        found = _lookup(db, tg_chat_id, tg_message_id, now)
        if found is not None:
            return {"kind": "message", **found}
        has_posts = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()
        if has_posts and db.execute(_POST, (tg_chat_id, tg_message_id, now - KEEP_SECONDS)).fetchone():
            return {"kind": "post"}
        return None
    finally:
        db.close()


class Links:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self._clock = clock
        self._db = sqlite3.connect(str(self.path), timeout=2.0, isolation_level=None)
        if os.name == "posix":
            os.chmod(self.path, 0o600)
        db = self._db
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS seen (max_chat_id INTEGER NOT NULL, "
                   "max_message_id INTEGER NOT NULL, time_ms INTEGER NOT NULL, tg_chat_id INTEGER, "
                   "tg_message_id INTEGER, created REAL NOT NULL, max_sender_id INTEGER, "
                   "PRIMARY KEY (max_chat_id, max_message_id))")
        columns = {row[1] for row in db.execute("PRAGMA table_info(seen)")}
        if "max_sender_id" not in columns:  # a bridge.db of 0.3.0
            db.execute("ALTER TABLE seen ADD COLUMN max_sender_id INTEGER")
        db.execute("CREATE INDEX IF NOT EXISTS seen_tg ON seen (tg_chat_id, tg_message_id)")
        db.execute("CREATE TABLE IF NOT EXISTS posts (tg_chat_id INTEGER NOT NULL, tg_message_id INTEGER NOT NULL, "
                   "max_sender_id INTEGER, created REAL NOT NULL, PRIMARY KEY (tg_chat_id, tg_message_id))")
        db.execute("CREATE TABLE IF NOT EXISTS hidden (max_user_id INTEGER PRIMARY KEY, created REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS commands (tg_chat_id INTEGER NOT NULL, tg_message_id INTEGER NOT NULL, "
                   "created REAL NOT NULL, PRIMARY KEY (tg_chat_id, tg_message_id))")
        db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        old = self._clock() - KEEP_SECONDS
        for table in ("seen", "posts", "commands"):
            db.execute(f"DELETE FROM {table} WHERE created < ?", (old,))  # noqa: S608 - fixed names

    # -- MAX messages ----------------------------------------------------------------------
    def seen(self, max_chat_id: int, max_message_id: int) -> bool:
        row = self._db.execute("SELECT 1 FROM seen WHERE max_chat_id = ? AND max_message_id = ?",
                               (max_chat_id, max_message_id)).fetchone()
        return row is not None

    def last_time(self, max_chat_id: int):
        """MAX time of the newest handled message of the chat, or None."""
        return self._db.execute("SELECT max(time_ms) FROM seen WHERE max_chat_id = ?",
                                (max_chat_id,)).fetchone()[0]

    def mark(self, max_chat_id: int, max_message_id: int, time_ms: int, *, tg_chat_id=None, tg_message_id=None,
             sender_id=None):
        self._db.execute("INSERT OR IGNORE INTO seen (max_chat_id, max_message_id, time_ms, tg_chat_id, "
                         "tg_message_id, created, max_sender_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (max_chat_id, max_message_id, time_ms, tg_chat_id, tg_message_id, self._clock(), sender_id))

    def lookup(self, tg_chat_id: int, tg_message_id: int):
        return _lookup(self._db, tg_chat_id, tg_message_id, self._clock())

    # -- other posts of the bot ------------------------------------------------------------
    def post(self, tg_chat_id: int, tg_message_id: int, *, sender_id=None):
        self._db.execute("INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?)",
                         (tg_chat_id, tg_message_id, sender_id, self._clock()))

    def sender_of(self, tg_chat_id: int, tg_message_id: int):
        """Whom a post of the bot is about: `{"sender_id", "max_chat_id", "max_message_id"}` (the MAX
        ids only for a bridge post; `sender_id` None when 0.3.0 did not keep it), or None."""
        since = self._clock() - KEEP_SECONDS
        row = self._db.execute("SELECT max_sender_id, max_chat_id, max_message_id FROM seen WHERE tg_chat_id = ? "
                               "AND tg_message_id = ? AND created >= ?", (tg_chat_id, tg_message_id, since)).fetchone()
        if row is not None:
            return {"sender_id": row[0], "max_chat_id": row[1], "max_message_id": row[2]}
        row = self._db.execute(_POST, (tg_chat_id, tg_message_id, since)).fetchone()
        if row is not None:
            return {"sender_id": row[0], "max_chat_id": None, "max_message_id": None}
        return None

    # -- hidden senders --------------------------------------------------------------------
    def is_hidden(self, max_user_id) -> bool:
        return self._db.execute("SELECT 1 FROM hidden WHERE max_user_id = ?", (max_user_id,)).fetchone() is not None

    def hidden_count(self) -> int:
        return self._db.execute("SELECT count(*) FROM hidden").fetchone()[0]

    def apply(self, tg_chat_id: int, tg_message_id: int, max_user_id: int, hide: bool) -> str:
        """One command, once: `duplicate` (this Telegram message was taken before), `changed` or
        `unchanged`. The mark of the command and the change are one transaction."""
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            taken = db.execute("INSERT OR IGNORE INTO commands VALUES (?, ?, ?)",
                               (tg_chat_id, tg_message_id, self._clock())).rowcount
            if not taken:
                db.execute("ROLLBACK")
                return "duplicate"
            if hide:
                changed = db.execute("INSERT OR IGNORE INTO hidden VALUES (?, ?)",
                                     (max_user_id, self._clock())).rowcount
            else:
                changed = db.execute("DELETE FROM hidden WHERE max_user_id = ?", (max_user_id,)).rowcount
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return "changed" if changed else "unchanged"

    # -- state -----------------------------------------------------------------------------
    def get(self, key: str):
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str):
        self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))

    def close(self):
        self._db.close()
