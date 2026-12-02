"""The observer (0.9.1): does MAX tell this account about edits, deletions and read marks, and what does a mark mean?

Nothing is done with these events yet. Each one is a line in the sidecar log with codes only: never a chat,
message or user id, a time, a text or a name. A few days of these lines decide what comes next: edits and
deletions mirrored in the topic, a read mark on a reply, marking a chat read after a reply from the topic.

- `edit by=self|peer`; `delete by=self|peer|unknown ids=1|many ttl=yes|no` (`unknown`: MAX sent only ids);
  `delete_range` (opcode 140, which PyMax 2.5.0 does not dispatch).
- `read by=self|peer unread=yes|no mark=...`: the mark against the account's own messages in that chat
  since the sidecar started: `equals_send` (the time of one of the last few), `after_last_send`,
  `before_last_send`, `no_send`. A mark of the account itself adds `soon=yes|no`: within 10 s of its last
  message there, which means MAX marks the chat read on sending.

One observer per process (`observer`): the adapter reports events, `send.deliver` the messages MAX took.
"""
import logging
import time
from collections import deque

log = logging.getLogger("max_messenger.sidecar.observe")
RECENT = 5    # own messages remembered per chat
SOON = 10.0   # seconds


def _yes(flag) -> str:
    return "yes" if flag else "no"


def _by(own) -> str:
    return "unknown" if own is None else "self" if own else "peer"


class Observer:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._sent = {}  # chat id → deque of (MAX time of an own message, clock when it was taken)

    def sent(self, chat_id, max_time):
        """An own message MAX took in `chat_id`; `max_time` is its time in MAX (ms)."""
        if type(max_time) is not int:
            return
        self._sent.setdefault(chat_id, deque(maxlen=RECENT)).append((max_time, self._clock()))

    def edit(self, *, own):
        log.info("observe edit by=%s", _by(own))

    def delete(self, *, own, ids, ttl):
        log.info("observe delete by=%s ids=%s ttl=%s", _by(own), "1" if ids == 1 else "many", _yes(ttl))

    def delete_range(self):
        log.info("observe delete_range")

    def read(self, chat_id, *, own, mark, unread):
        recent = self._sent.get(chat_id) or ()
        if not recent:
            where = "no_send"
        elif any(mark == sent for sent, _ in recent):
            where = "equals_send"
        else:
            where = "after_last_send" if mark > recent[-1][0] else "before_last_send"
        line = f"observe read by={_by(own)} unread={_yes(unread)} mark={where}"
        if own:
            line += f" soon={_yes(recent and self._clock() - recent[-1][1] <= SOON)}"
        log.info(line)


observer = Observer()
