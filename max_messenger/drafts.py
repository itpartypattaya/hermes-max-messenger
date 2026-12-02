"""Pending send drafts and approval evidence, in the memory of this Hermes process only.

The draft itself (its text, its chat) lives in the sidecar; the plugin keeps what the approval hook
needs without any I/O: the id the sidecar gave, the session, the chat name and the text length.
A Hermes restart drops all of it, so a confirmation never outlives the process that asked for it.
One pending draft per session: a new draft supersedes the old one, so one approval can never
confirm two messages.
"""
import threading
import time
from dataclasses import dataclass
from typing import Optional

DRAFT_TTL_SECONDS = 600
APPROVED_CHOICES = {"once", "session", "always"}


@dataclass
class Draft:
    draft_id: str
    session_key: str
    chat_id: int
    title: Optional[str]
    length: int
    created: float
    approved: bool = False
    kind: str = "send"  # "send" | "forward" (0.8.0) | "story" (0.9.0): what the card names


class Drafts:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._by_id: dict[str, Draft] = {}

    def create(self, session_key: str, draft_id: str, chat_id: int, title, length: int, kind: str = "send") -> Draft:
        with self._lock:
            self._drop_session(session_key)
            draft = Draft(draft_id, session_key, chat_id, title, length, self._clock(), kind=kind)
            self._by_id[draft_id] = draft
            return draft

    def drop_session(self, session_key: str) -> None:
        """A new draft was asked for: the older ones of this session are gone in the sidecar too."""
        with self._lock:
            self._drop_session(session_key)

    def _drop_session(self, session_key):
        for old in [d for d in self._by_id.values() if d.session_key == session_key]:
            del self._by_id[old.draft_id]

    def pending(self, draft_id: str, session_key: str) -> Optional[Draft]:
        """The live draft with this id in this session, or None (unknown, expired, other session)."""
        with self._lock:
            draft = self._by_id.get(draft_id)
            if draft is None or draft.session_key != session_key:
                return None
            if self._clock() - draft.created > DRAFT_TTL_SECONDS:
                del self._by_id[draft_id]
                return None
            return draft

    def record_approval(self, pattern_key: str, choice: str) -> Optional[str]:
        """Mark the draft named by an approval answer; returns its id when the answer approves it."""
        prefix = "plugin_rule:max_send:"
        if not pattern_key.startswith(prefix) or choice not in APPROVED_CHOICES:
            return None
        draft_id = pattern_key[len(prefix):]
        with self._lock:
            draft = self._by_id.get(draft_id)
            if draft is None:
                return None
            draft.approved = True
            return draft_id

    def consume_approved(self, draft_id: str, session_key: str) -> Optional[Draft]:
        """Take an approved, live draft out (one use). None when there is no evidence for it."""
        with self._lock:
            draft = self._by_id.get(draft_id)
            if (draft is None or draft.session_key != session_key or not draft.approved
                    or self._clock() - draft.created > DRAFT_TTL_SECONDS):
                return None
            del self._by_id[draft_id]
            return draft
