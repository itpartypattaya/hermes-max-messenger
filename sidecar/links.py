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
  it on does not post the archive; when a sender was shown again (`shown_at:<MAX user>`), so what they
  wrote before that stays out, also when it reaches the bridge only later (a gap, a waiting queue).
- `topics` (0.5.0, the bridge in a direct chat with the bot): the Telegram topic of each MAX chat. A
  row is never dropped and never moved to another topic: a topic made again is a new row, and the
  old one stays with `current = 0`, so the hook keeps a topic the bridge left from the model too.
  One topic stands for one MAX chat (primary key), and a MAX chat has one current topic per chat
  with the bot. `intro_message_id` is the first post of the topic (what goes from it to MAX).
  The hook of the gateway and the guard plugin of an install read this table: its columns are a
  contract (README).
- `read_to`: per MAX chat, the time up to which every message is handled: its history was read and nothing in it
  was left to post. Only such a reading moves it (a live message may come before an older one that was missed),
  and dropping old rows of `seen` does not.
Rows of `seen`, `posts` and `commands` older than 90 days are dropped on open, `topics` and `read_to` never. Ids
and times only: no text, no names, no numbers.

A `bridge.db` of 0.3.0 has `seen` without `max_sender_id`: the column is added on open, old rows
keep NULL there (their sender is asked from MAX when it is needed). One without `read_to` (up to 0.10.1) gets it
from the newest handled message of each chat, which is what those versions went by.

`seen.post_kind` (0.10.0): how the post went out — `text` (sendMessage), `media` (a photo or a file with a
caption) or `voice` — so an edit from MAX uses the method Telegram takes. Rows of 0.9 keep NULL. A post
deleted or marked deleted because its MAX message was deleted loses its Telegram ids (`unlink`): a later
edit finds nothing, and a reply to it is no longer a reply to that MAX message.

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


class Unavailable(Exception):
    """The bridge database cannot be read, or has no `topics`: the caller keeps topics closed."""


def dm_lookup(path, tg_chat_id: int, thread_id, reply_to, quote_thread, *, timeout: float = 0.5) -> dict:
    """What the bridge knows about a message in its direct chat, for the hook. Read-only, never creates
    the file. `{"topic": {"max_chat_id", "current"} or None, "quote": None or {"kind": "message",
    "max_chat_id", "max_message_id"} / {"kind": "post"} / {"kind": "thread", "max_chat_id"}, "quote_topic_chat":
    the MAX chat of the bridge topic the quoted message sits in, or None}`:
    the quote is the bridge's when the quoted message sits in a bridge topic, or is a post of the
    bridge (kept 90 days). Raises `Unavailable` when the file is missing, unreadable or has no `topics`.
    """
    if not Path(path).exists():
        raise Unavailable("missing")
    try:
        db = _open_read(path, timeout)  # mode=rw: a WAL database needs its -shm; never creates the file
        try:
            has = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'topics'").fetchone()
            if not has:
                raise Unavailable("no_topics")
            topic = _topic_row(db, tg_chat_id, thread_id) if thread_id is not None else None
            # the quoted message itself first (a post of a person, an answer of the bot), its topic last:
            # every message quoted inside a topic carries that topic's id
            quote = None
            if reply_to is not None:
                found = _lookup(db, tg_chat_id, reply_to, time.time())
                if found is not None:
                    quote = {"kind": "message", **found}
                elif db.execute(_POST, (tg_chat_id, reply_to, time.time() - KEEP_SECONDS)).fetchone():
                    quote = {"kind": "post"}
            row = _topic_row(db, tg_chat_id, quote_thread) if quote_thread is not None else None
            if quote is None and row is not None:
                quote = {"kind": "thread", "max_chat_id": row["max_chat_id"]}
            return {"topic": topic, "quote": quote, "quote_topic_chat": None if row is None else row["max_chat_id"]}
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from exc


def _topic_row(db, tg_chat_id, thread_id):
    row = db.execute("SELECT max_chat_id, current FROM topics WHERE tg_chat_id = ? AND thread_id = ?",
                     (tg_chat_id, thread_id)).fetchone()
    return {"max_chat_id": row[0], "current": bool(row[1])} if row else None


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
        if "post_kind" not in columns:  # a bridge.db of 0.9
            db.execute("ALTER TABLE seen ADD COLUMN post_kind TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS seen_tg ON seen (tg_chat_id, tg_message_id)")
        db.execute("CREATE TABLE IF NOT EXISTS posts (tg_chat_id INTEGER NOT NULL, tg_message_id INTEGER NOT NULL, "
                   "max_sender_id INTEGER, created REAL NOT NULL, PRIMARY KEY (tg_chat_id, tg_message_id))")
        db.execute("CREATE TABLE IF NOT EXISTS hidden (max_user_id INTEGER PRIMARY KEY, created REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS commands (tg_chat_id INTEGER NOT NULL, tg_message_id INTEGER NOT NULL, "
                   "created REAL NOT NULL, PRIMARY KEY (tg_chat_id, tg_message_id))")
        db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS topics (tg_chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, "
                   "max_chat_id INTEGER NOT NULL, current INTEGER NOT NULL, intro_message_id INTEGER, "
                   "created REAL NOT NULL, PRIMARY KEY (tg_chat_id, thread_id))")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS topics_current ON topics (tg_chat_id, max_chat_id) "
                   "WHERE current = 1")
        if "card_message_id" not in {row[1] for row in db.execute("PRAGMA table_info(topics)")}:  # a db of 0.5.0
            db.execute("ALTER TABLE topics ADD COLUMN card_message_id INTEGER")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'read_to'").fetchone():
            db.execute("CREATE TABLE read_to AS SELECT max_chat_id, max(time_ms) AS time_ms FROM seen "
                       "GROUP BY max_chat_id")  # one statement: never a table without its rows
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS read_to_chat ON read_to (max_chat_id)")
        old = self._clock() - KEEP_SECONDS
        for table in ("seen", "posts", "commands"):
            db.execute(f"DELETE FROM {table} WHERE created < ?", (old,))  # noqa: S608 - fixed names

    # -- MAX messages ----------------------------------------------------------------------
    def seen(self, max_chat_id: int, max_message_id: int) -> bool:
        row = self._db.execute("SELECT 1 FROM seen WHERE max_chat_id = ? AND max_message_id = ?",
                               (max_chat_id, max_message_id)).fetchone()
        return row is not None

    def read_to(self, max_chat_id: int) -> int:
        """MAX time up to which every message of the chat is handled; 0 when its history was never read."""
        row = self._db.execute("SELECT time_ms FROM read_to WHERE max_chat_id = ?", (max_chat_id,)).fetchone()
        return row[0] if row else 0

    def set_read_to(self, max_chat_id: int, time_ms: int):
        self._db.execute("INSERT OR REPLACE INTO read_to (max_chat_id, time_ms) VALUES (?, ?)",
                         (max_chat_id, max(time_ms, self.read_to(max_chat_id))))

    def mark(self, max_chat_id: int, max_message_id: int, time_ms: int, *, tg_chat_id=None, tg_message_id=None,
             sender_id=None, post_kind=None):
        self._db.execute("INSERT OR IGNORE INTO seen (max_chat_id, max_message_id, time_ms, tg_chat_id, "
                         "tg_message_id, created, max_sender_id, post_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (max_chat_id, max_message_id, time_ms, tg_chat_id, tg_message_id, self._clock(), sender_id,
                          post_kind))

    def post_of(self, max_chat_id: int, max_message_id: int):
        """The post a MAX message became: `{"tg_chat_id", "tg_message_id", "created", "post_kind"}`, or None
        when it is not in `seen` or has no post (a summary, a hidden sender, an upload with no answer)."""
        row = self._db.execute("SELECT tg_chat_id, tg_message_id, created, post_kind FROM seen "
                               "WHERE max_chat_id = ? AND max_message_id = ? AND tg_message_id IS NOT NULL",
                               (max_chat_id, max_message_id)).fetchone()
        return None if row is None else dict(zip(("tg_chat_id", "tg_message_id", "created", "post_kind"), row))

    def unlink(self, max_chat_id: int, max_message_id: int):
        """The post of a deleted MAX message is gone or marked: the row stays (handled), its post is forgotten."""
        self._db.execute("UPDATE seen SET tg_chat_id = NULL, tg_message_id = NULL "
                         "WHERE max_chat_id = ? AND max_message_id = ?", (max_chat_id, max_message_id))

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

    def left_out(self, max_user_id, time_ms: int) -> bool:
        """A message that stays out of the topic: its sender is hidden, or it is older than the last `!вернуть`."""
        return self.is_hidden(max_user_id) or time_ms <= int(self.get(f"shown_at:{max_user_id}") or 0)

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
                if changed:
                    self.put(f"shown_at:{max_user_id}", str(int(self._clock() * 1000)))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return "changed" if changed else "unchanged"

    def take_command(self, tg_chat_id: int, tg_message_id: int) -> bool:
        """Mark a Telegram message as a command taken (0.8.0, `!удалить`); False when it was taken before."""
        with self._db:
            return bool(self._db.execute("INSERT OR IGNORE INTO commands VALUES (?, ?, ?)",
                                         (tg_chat_id, tg_message_id, self._clock())).rowcount)

    # -- topics of the direct chat (0.5.0) --------------------------------------------------
    def add_topic(self, tg_chat_id: int, thread_id: int, max_chat_id: int):
        """The new current topic of a MAX chat; the one it had stays, no longer current."""
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("UPDATE topics SET current = 0 WHERE tg_chat_id = ? AND max_chat_id = ?",
                       (tg_chat_id, max_chat_id))
            db.execute("INSERT INTO topics (tg_chat_id, thread_id, max_chat_id, current, intro_message_id, created) "
                       "VALUES (?, ?, ?, 1, NULL, ?)",
                       (tg_chat_id, thread_id, max_chat_id, self._clock()))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def topic_of(self, tg_chat_id: int, max_chat_id: int):
        """The current topic of a MAX chat: `{"thread_id", "intro_message_id", "card_message_id"}`, or None.
        `card_message_id`: the pinned card of the person (0.5.2); 0 for a topic without one (a group)."""
        row = self._db.execute("SELECT thread_id, intro_message_id, card_message_id FROM topics WHERE tg_chat_id = ? "
                               "AND max_chat_id = ? AND current = 1", (tg_chat_id, max_chat_id)).fetchone()
        return {"thread_id": row[0], "intro_message_id": row[1], "card_message_id": row[2]} if row else None

    def set_card(self, tg_chat_id: int, thread_id: int, message_id: int):
        self._db.execute("UPDATE topics SET card_message_id = ? WHERE tg_chat_id = ? AND thread_id = ?",
                         (message_id, tg_chat_id, thread_id))

    def without_card(self, tg_chat_id: int) -> list:
        """The MAX chats whose current topic has no card yet."""
        return [r[0] for r in self._db.execute("SELECT max_chat_id FROM topics WHERE tg_chat_id = ? AND current = 1 "
                                               "AND card_message_id IS NULL ORDER BY created", (tg_chat_id,))]

    def chat_of(self, tg_chat_id: int, thread_id: int):
        """The MAX chat a topic stands for: `{"max_chat_id", "current"}`, or None."""
        return _topic_row(self._db, tg_chat_id, thread_id)

    def current_chats(self, tg_chat_id: int) -> list:
        """The MAX chats with a current topic in this Telegram chat, oldest topic first."""
        return [r[0] for r in self._db.execute("SELECT max_chat_id FROM topics WHERE tg_chat_id = ? AND current = 1 "
                                               "ORDER BY created", (tg_chat_id,))]

    def latest_topic(self, tg_chat_id: int):
        """The current topic with the newest post of a MAX message, or None."""
        row = self._db.execute("SELECT t.thread_id FROM topics t LEFT JOIN seen s ON s.max_chat_id = t.max_chat_id "
                               "AND s.tg_chat_id = t.tg_chat_id WHERE t.tg_chat_id = ? AND t.current = 1 "
                               "ORDER BY s.created DESC, t.created DESC LIMIT 1", (tg_chat_id,)).fetchone()
        return row[0] if row else None

    def set_intro(self, tg_chat_id: int, thread_id: int, message_id: int):
        self._db.execute("UPDATE topics SET intro_message_id = ? WHERE tg_chat_id = ? AND thread_id = ?",
                         (message_id, tg_chat_id, thread_id))

    # -- state -----------------------------------------------------------------------------
    def get(self, key: str):
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str):
        self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))

    def close(self):
        self._db.close()
