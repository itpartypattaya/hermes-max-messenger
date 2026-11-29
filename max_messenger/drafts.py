"""Pending send drafts and approval evidence, in the memory of this Hermes process only.

A Hermes restart drops both, so a confirmation never outlives the process that asked for it.
One pending draft per session: a new draft supersedes the old one, so one approval can never
confirm two messages.
"""
import secrets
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
    text: str
    created: float
    approved: bool = False


class Drafts:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._by_id: dict[str, Draft] = {}

    def create(self, session_key: str, chat_id: int, text: str) -> Draft:
        with self._lock:
            for old in [d for d in self._by_id.values() if d.session_key == session_key]:
                del self._by_id[old.draft_id]
            draft = Draft(secrets.token_hex(8), session_key, chat_id, text, self._clock())
            self._by_id[draft.draft_id] = draft
            return draft

    def drop(self, draft_id: str) -> None:
        with self._lock:
            self._by_id.pop(draft_id, None)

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
