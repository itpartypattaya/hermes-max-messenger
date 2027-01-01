"""Sending through MAX: `prepare` a draft, `send` it at most once, `cancel` it, read its `outcome`.

A draft lives only in the memory of this sidecar process, bound to the Hermes session that made it
and to the current connection generation; a restart or a reconnect leaves nothing that can be sent.
It keeps the original text: PyMax formats markdown inside `send_message`, so the text is handed
over as the person saw it; `canonical(text)` (PyMax `format_markdown`) is kept for the check. What a person
wrote in a bridge topic goes literally instead (`deliver(literal=True)`): nothing in it is markup.

Order of a send (`deliver`, shared with bridge replies): journal `started` (on disk) →
`send_message` → journal `sent` with the MAX id → read the message back → `sent_verified` when
sender, chat, id, text, formatting and the reply link match, else `sent_unverified`. An exception without an id is `unknown`: MAX may have the message,
so it is never sent again. `NotSent` (MAX answered with an error) is `failed_before_send`.

Forwarding (0.8.0, `prepare_forward`): a draft of another kind, the same steps; the copy counts as checked when
it is a message of the account in the target chat whose FORWARD link points at the source chat and message.
A story (0.9.0, `prepare_story`): a draft holding a frozen picture (`story.py`), published by `story.publish`.
"""
import asyncio
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Optional

from . import observe
from . import story as stories
from .contract import NotSent, NotUploaded
from .read import all_attaches, forwarded_of

logger = logging.getLogger("max_messenger.sidecar.send")

TIMEOUT = 8.0                # one operation of MAX: finding a chat, a send with its check
FORWARD_WORST = 2 * TIMEOUT  # a forward reads its source again first
DRAFT_TTL = 600
WARN_WINDOW = 24 * 3600
QUOTE_CHARS = 120
UNCERTAIN = {"unknown", "sent_unverified"}
FINISHED_KEPT = 24 * 3600  # finished drafts stay readable in memory this long
CANCEL_REASONS = {"preview_failed", "too_long"}
STORY_REASONS = {  # why a story was not published (0.9.0): not a refusal of MAX
    "file_changed": "The story picture changed after the preview; nothing was published. Make a new draft.",
    "file_failed": "The picture could not be read or MAX did not take it; nothing was published.",
}
HINTS = {
    "auth_required": "The MAX session needs a person to sign in again in a terminal: `hermes max-messenger stop`, "
                     "`logout`, `login`, `start`, in this order. Tell the user; do not retry.",
    "disconnected": "MAX has not answered for a while; the sidecar tries again every 10 minutes. The user can run "
                    "`hermes max-messenger reconnect` to try now.",
    "reconnecting": "The sidecar is reconnecting to MAX; nothing was sent. Make a new draft in a minute.",
    "starting": "The sidecar is connecting to MAX. Try again in a few seconds.",
    "max_timeout": "MAX did not answer in time. Try again later.",
    "invalid_arguments": "Check the arguments: chat_id, reply_to, from_chat_id and message_id are integers "
                         "from max_chats and max_history, text is not empty.",
    "invalid_link": "The link must be https:// with a site name and no login in it.",
    "ffmpeg_missing": "Stories need ffmpeg on the machine of the plugin. Tell the user.",
    "file_not_found": "No picture at image_path. Give the path of a local JPEG, PNG or WebP file.",
    "not_an_image": "That file is not a picture ffmpeg can read (JPEG, PNG or WebP).",
    "too_big": "The picture is over 20 MB.",
    "stories_unavailable": "This sidecar cannot make stories.",
    "source_changed": "The message changed, was deleted or could not be read again after the preview; nothing "
                      "was forwarded. Make a new draft, so the user sees what goes.",
    "message_not_found": "MAX does not have this message in that chat. Take from_chat_id and message_id from "
                         "max_chats and max_history.",
    "chat_not_found": "MAX does not know this chat_id. Take it from max_chats.",
    "reply_not_found": "MAX does not have this message in the chat. Take reply_to from max_history.",
    "draft_unknown": "No such draft here (wrong id, another session, or the sidecar restarted). "
                     "Create a new draft.",
    "draft_expired": "The draft is older than 10 minutes. Create a new one.",
    "draft_stale": "The MAX connection was re-established after the draft. Create a new one.",
    "superseded": "A newer draft of this session replaced this one; it will not be sent.",
    "cancelled": "This draft was cancelled; it will not be sent.",
    "unknown": "The message may or may not have reached MAX. Do not send it again: read the chat "
               "with max_history and tell the user.",
    "failed_before_send": "MAX refused the message; it was not sent. Tell the user.",
    "sent_unverified": "MAX took the message, but reading it back did not match. Do not send it again: "
                       "check the chat with max_history.",
}


def _int(value) -> bool:
    return type(value) is int  # noqa: E721 - bool is not an id


def _code(value):
    value = getattr(value, "value", value)
    return value if value is None or isinstance(value, (int, str)) else str(value)


def _name(user) -> Optional[str]:
    for n in (user or {}).get("names") or []:
        full = n.get("name") or " ".join(p for p in (n.get("first_name"), n.get("last_name")) if p)
        if full:
            return full
    return None


def _fail(status, **fields):
    out = {"ok": False, "status": status, **fields}
    if status in HINTS:
        out["hint"] = HINTS[status]
    return out


def _elements(items) -> list:
    """Formatting as comparable tuples: what `format_markdown` makes and what MAX keeps.

    The start is `from_` in what `format_markdown` makes, but `from` (with `from_` None) in a message
    read back from MAX (PyMax 2.5.0, seen live 30.11.2026).
    """
    out = []
    for e in items or []:
        attributes = e.get("attributes") or {}
        start = e.get("from_") if e.get("from_") is not None else e.get("from")
        out.append((str(_code(e.get("type"))), start, e.get("length"), attributes.get("url")))
    return sorted(out, key=repr)


ATTACH_TYPES = {"photo": "PHOTO", "document": "FILE", "audio": "FILE", "video": "VIDEO", "voice": "AUDIO"}


async def deliver(adapter, journal, key, *, chat_id, text, reply_to, canonical, account_id, timeout,
                  fields, track=lambda state, message_id: None, label=None, attachment=None, forward=None,
                  literal=False):
    """Send one message at most once and check it; the final state and the MAX message id.

    Used by agent sends (`Sender`) and bridge replies. Every state is on disk before the next step;
    `fields` go into each journal record (the source, Telegram ids); `track(state, id)` follows them.
    `attachment` (bridge, 0.5.0): `{"kind", "data", "name", "duration"}`, uploaded by PyMax inside the
    send; MAX not taking it means not sent (`NotUploaded`), and the send is checked only when the
    message read back has an attachment of that kind.
    `forward` (0.8.0): `(source chat, source message)`: the message is forwarded instead of a text sent.
    `literal`: the text goes character for character, without markdown (`canonical` is then `(text, [])`).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    label = label or key[:6]

    def step(state, message_id=None, **extra):
        ids = {"max_message_id": message_id} if message_id is not None else {}
        journal.record(key, state, chat_id=chat_id, **fields, **ids, **extra)
        track(state, message_id)
        return state, message_id

    step("started")
    try:
        if forward is not None:
            sent = await asyncio.wait_for(adapter.forward_message(chat_id, forward[1], forward[0]), timeout=timeout)
        elif attachment is None:
            sent = await asyncio.wait_for(adapter.send_message(chat_id, text, reply_to, literal=literal),
                                          timeout=timeout)
        else:
            sent = await asyncio.wait_for(adapter.send_message(chat_id, text, reply_to, attachment=attachment,
                                                               literal=literal), timeout=timeout)
    except NotUploaded:
        return step("failed_before_send", reason="file_failed")
    except NotSent:
        return step("failed_before_send", reason="max_refused")
    except Exception as exc:  # timeout, lost connection, a response PyMax could not read
        logger.warning("send %s: outcome unknown (%s)", label, type(exc).__name__)
        return step("unknown", reason="timeout" if isinstance(exc, asyncio.TimeoutError) else "error")
    message_id = (sent or {}).get("id")
    if not _int(message_id):
        return step("unknown", reason="no_id")
    step("sent", message_id)
    observe.observer.sent(chat_id, sent.get("time"))
    try:
        back = await asyncio.wait_for(adapter.get_message(chat_id, message_id),
                                      timeout=max(deadline - loop.time(), 0.01))
    except Exception as exc:  # the message is in MAX; only the check could not be made
        logger.warning("send %s: read back failed (%s)", label, type(exc).__name__)
        back = None
    if forward is not None:
        ok = _forwards(back, chat_id=chat_id, account_id=account_id, message_id=message_id, source=forward)
    else:
        ok = _matches(back, chat_id=chat_id, reply_to=reply_to, canonical=canonical, account_id=account_id,
                      message_id=message_id, attach=None if attachment is None else ATTACH_TYPES[attachment["kind"]])
    if ok:
        return step("sent_verified", message_id)
    return step("sent_unverified", message_id, reason="mismatch" if back else "not_read_back")


def _matches(back, *, chat_id, reply_to, canonical, account_id, message_id, attach=None) -> bool:
    if not back:
        return False
    if attach is not None and attach not in {str(_code(a.get("type"))) for a in back.get("attaches") or []}:
        return False
    text, elements = canonical
    link = back.get("link") or {}
    quoted = link.get("message") if isinstance(link.get("message"), dict) else {}
    if reply_to is None:
        reply_ok = _code(link.get("type")) != "REPLY"
    else:
        reply_ok = _code(link.get("type")) == "REPLY" and quoted.get("id") == reply_to
    return (back.get("id") == message_id and back.get("sender") == account_id
            and back.get("chat_id") == chat_id and (back.get("text") or "") == text
            and _elements(back.get("elements")) == _elements(elements) and reply_ok)


def _forwards(back, *, chat_id, account_id, message_id, source) -> bool:
    """The copy read back is ours, in the target chat, and forwards the very source message (0.8.0)."""
    if not back:
        return False
    link = back.get("link") or {}
    inner = link.get("message") if isinstance(link.get("message"), dict) else {}
    return (back.get("id") == message_id and back.get("sender") == account_id and back.get("chat_id") == chat_id
            and _code(link.get("type")) == "FORWARD" and link.get("chat_id") == source[0]
            and inner.get("id") == source[1])


def _title(chat, names, me) -> Optional[str]:
    """How a person knows a chat: a dialog by the other person (yourself in the chat with yourself)."""
    if _code(chat.get("type")) == "DIALOG":
        others = [p for p in (chat.get("participants") or {}) if p != me.get("id")]
        return names.get(others[0] if others else me.get("id"))
    return chat.get("title")


def _revision(message) -> str:
    """What a forward carries, as a sum: the text, and each attachment by kind and id (0.8.0, review)."""
    attaches = [(str(_code(a.get("type"))), a.get("file_id") or a.get("photo_id") or a.get("video_id")
                 or a.get("audio_id")) for a in all_attaches(message)]
    inner = forwarded_of(message) or {}
    body = json.dumps([message.get("text") or "", inner.get("text") or "", attaches], ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _quote(text) -> str:
    text = text or ""
    return text[:QUOTE_CHARS] + "…" if len(text) > QUOTE_CHARS else text


@dataclass
class _Draft:
    draft_id: str
    session_key: str
    chat_id: int
    text: str
    reply_to: Optional[int]
    canonical: tuple
    generation: int
    account_id: int
    created: float
    state: str = "prepared"
    message_id: Optional[int] = None
    finished: Optional[float] = None
    kind: str = "send"                      # "send" | "forward" (0.8.0) | "story" (0.9.0)
    source: Optional[tuple] = None          # a forward: (source chat, source message, its revision)
    story: Optional[tuple] = None           # a story: (frozen picture, its sha256, link or None)


class Sender:
    def __init__(self, conn, journal, *, clock=time.time, timeout=TIMEOUT, ttl=DRAFT_TTL, stories=None):
        self._conn = conn
        self._stories = stories
        self._journal = journal
        self._clock = clock
        self._timeout = timeout
        self._ttl = ttl
        self._drafts = {}

    # -- helpers ---------------------------------------------------------------------------
    def _adapter(self):
        adapter = self._conn.adapter
        if adapter is None:
            return None, _fail(self._conn.status()["state"])
        return adapter, None

    def _finish(self, draft, state, **fields):
        self._journal.record(draft.draft_id, state, chat_id=draft.chat_id, source="tool", **fields)
        draft.state, draft.finished = state, self._clock()

    def _answer(self, draft):
        out = {"ok": draft.state in ("sent_verified", "sent_unverified"), "status": draft.state,
               "draft_id": draft.draft_id, "chat_id": draft.chat_id}
        if draft.message_id is not None:
            out["message_id"] = draft.message_id
        if draft.state in HINTS:
            out["hint"] = HINTS[draft.state]
        return out

    def _live(self, draft) -> bool:
        """A prepared draft still in its time; an old one is closed as `expired`."""
        if draft.state != "prepared":
            return False
        if self._clock() - draft.created > self._ttl:
            self._finish(draft, "expired")
            return False
        return True

    def _forget_old(self):
        now = self._clock()
        for draft_id, d in list(self._drafts.items()):
            if d.state == "prepared":
                self._live(d)
            elif d.finished is not None and now - d.finished > FINISHED_KEPT:
                del self._drafts[draft_id]

    def _recent_uncertain(self, chat_id) -> bool:
        since = self._clock() - WARN_WINDOW
        return any(rec.get("chat_id") == chat_id and rec.get("state") in UNCERTAIN
                   and rec.get("time", 0) >= since for rec in self._journal.records())

    @staticmethod
    def _session(args):
        key = args.get("session_key")
        return key if isinstance(key, str) and 0 < len(key) <= 256 else None

    # -- operations ------------------------------------------------------------------------
    async def prepare(self, args):
        session_key, chat_id, text = self._session(args), args.get("chat_id"), args.get("text")
        reply_to = args.get("reply_to")
        if (session_key is None or not _int(chat_id) or not isinstance(text, str) or not text.strip()
                or (reply_to is not None and not _int(reply_to))):
            return _fail("invalid_arguments")
        adapter, refused = self._adapter()
        if refused:
            return refused
        me = adapter.me()
        status = self._conn.status()

        async def look_up():
            chat = await adapter.chat(chat_id)
            if chat is None:
                return None, None, {}
            quoted = await adapter.get_message(chat_id, reply_to) if reply_to is not None else None
            wanted = set()
            if _code(chat.get("type")) == "DIALOG":
                wanted |= {p for p in (chat.get("participants") or {}) if p != me.get("id")}
            if quoted and _int(quoted.get("sender")) and quoted["sender"] != me.get("id"):
                wanted.add(quoted["sender"])
            users = await adapter.users(sorted(wanted)) if wanted else []
            return chat, quoted, {u["id"]: _name(u) for u in users}

        try:
            chat, quoted, names = await asyncio.wait_for(look_up(), timeout=self._timeout)
        except asyncio.TimeoutError:
            return _fail("max_timeout")
        if chat is None:
            return _fail("chat_not_found")
        if reply_to is not None and quoted is None:
            return _fail("reply_not_found")
        names[me.get("id")] = _name(me)
        draft = self._new_draft(session_key, chat_id, text, reply_to, adapter.canonical(text), status)
        answer = {"ok": True, "status": "draft_ready", "draft_id": draft.draft_id, "expires_in": self._ttl,
                  "chat": self._chat_view(chat, names, me), "reply_to": None,
                  "warning": "recent_uncertain_send" if self._recent_uncertain(chat_id) else None}
        if quoted is not None:
            answer["reply_to"] = {"id": reply_to, "sender_name": names.get(quoted.get("sender")),
                                  "text": _quote(quoted.get("text"))}
        return answer

    def _new_draft(self, session_key, chat_id, text, reply_to, canonical, status, **kind):
        """One pending draft per session: the older one is closed as `superseded`."""
        self._forget_old()
        for old in self._drafts.values():
            if old.session_key == session_key and old.state == "prepared":
                self._finish(old, "superseded")
        draft = _Draft(secrets.token_hex(8), session_key, chat_id, text, reply_to, canonical,
                       status["generation"], status["account_id"], self._clock(), **kind)
        self._journal.record(draft.draft_id, "prepared", chat_id=chat_id, source="tool")
        self._drafts[draft.draft_id] = draft
        return draft

    @staticmethod
    def _chat_view(chat, names, me) -> dict:
        return {"chat_id": chat["id"], "type": _code(chat.get("type")), "title": _title(chat, names, me),
                "participants": chat.get("participants_count")}

    async def prepare_forward(self, args):
        """A draft of forwarding one message to one chat (0.8.0): where from, what, where to. Forwards nothing."""
        session_key = self._session(args)
        chat_id, source_chat_id, message_id = args.get("chat_id"), args.get("from_chat_id"), args.get("message_id")
        if (session_key is None or not _int(chat_id) or not _int(source_chat_id) or not _int(message_id)
                or message_id <= 0):
            return _fail("invalid_arguments")
        adapter, refused = self._adapter()
        if refused:
            return refused
        me = adapter.me()
        status = self._conn.status()

        async def look_up():
            target = await adapter.chat(chat_id)
            source_chat = await adapter.chat(source_chat_id)
            source = await adapter.get_message(source_chat_id, message_id) if source_chat is not None else None
            wanted = set()
            for chat in (target, source_chat):
                if chat is not None and _code(chat.get("type")) == "DIALOG":
                    wanted |= {p for p in (chat.get("participants") or {}) if p != me.get("id")}
            if source and _int(source.get("sender")) and source["sender"] != me.get("id"):
                wanted.add(source["sender"])
            users = await adapter.users(sorted(wanted)) if wanted else []
            return target, source_chat, source, {u["id"]: _name(u) for u in users}

        try:
            target, source_chat, source, names = await asyncio.wait_for(look_up(), timeout=self._timeout)
        except asyncio.TimeoutError:
            return _fail("max_timeout")
        if target is None:
            return _fail("chat_not_found")
        if source_chat is None or source is None or _code(source.get("status")) == "REMOVED":
            return _fail("message_not_found")
        names[me.get("id")] = _name(me)
        draft = self._new_draft(session_key, chat_id, "", None, None, status, kind="forward",
                                source=(source_chat_id, message_id, _revision(source)))
        inner = forwarded_of(source) or {}
        return {"ok": True, "status": "draft_ready", "draft_id": draft.draft_id, "expires_in": self._ttl,
                "kind": "forward", "chat": self._chat_view(target, names, me),
                "source": {"chat_id": source_chat_id, "type": _code(source_chat.get("type")),
                           "title": _title(source_chat, names, me), "message_id": message_id,
                           "sender_name": names.get(source.get("sender")),
                           "time": source.get("time") if _int(source.get("time")) else None,
                           "text": _quote(source.get("text") or inner.get("text")),
                           "attachments": [_code(a.get("type")) for a in all_attaches(source)]},
                "warning": "recent_uncertain_send" if self._recent_uncertain(chat_id) else None}

    async def prepare_story(self, args):
        """A draft of a story of the account (0.9.0): the picture made into a frozen story picture, the link
        checked. Publishes nothing; the plugin shows the picture itself before the card."""
        session_key, image_path, link = self._session(args), args.get("image_path"), args.get("link")
        if (session_key is None or not isinstance(image_path, str) or not image_path
                or (link is not None and not isinstance(link, str))):
            return _fail("invalid_arguments")
        shown = None
        if link is not None:
            shown, bad = stories.check_link(link)
            if bad:
                return _fail(bad)
        adapter, refused = self._adapter()
        if refused:
            return refused
        if self._stories is None:
            return _fail("stories_unavailable")
        try:
            frozen, digest = await self._stories.prepare(image_path)
        except stories.StoryError as exc:
            return _fail(exc.code)
        status = self._conn.status()
        draft = self._new_draft(session_key, status["account_id"], "", None, None, status, kind="story",
                                story=(str(frozen), digest, link))
        return {"ok": True, "status": "draft_ready", "draft_id": draft.draft_id, "expires_in": self._ttl,
                "kind": "story", "image": str(frozen), "digest": digest, "link": shown, "audience": "contacts",
                "hours": 48,
                "warning": "recent_uncertain_send" if self._recent_uncertain(status["account_id"]) else None}

    async def cancel(self, args):
        session_key, draft_id = self._session(args), args.get("draft_id")
        if session_key is None or not isinstance(draft_id, str):
            return _fail("invalid_arguments")
        draft = self._drafts.get(draft_id)
        if draft is None or draft.session_key != session_key:
            return _fail("draft_unknown")
        if self._live(draft):
            reason = args.get("reason")
            self._finish(draft, "cancelled", reason=reason if reason in CANCEL_REASONS else "cancelled")
        return self._answer(draft)

    async def send(self, args):
        session_key, draft_id = self._session(args), args.get("draft_id")
        if session_key is None or not isinstance(draft_id, str):
            return _fail("invalid_arguments")
        draft = self._drafts.get(draft_id)
        if draft is None or draft.session_key != session_key:
            return _fail("draft_unknown")
        if draft.state == "prepared" and not self._live(draft):
            return _fail("draft_expired", draft_id=draft_id)
        if draft.state != "prepared":
            return self._answer(draft)  # one send per draft: a second call reads the outcome
        adapter, refused = self._adapter()
        if refused:
            return refused
        status = self._conn.status()
        if status["generation"] != draft.generation or status["account_id"] != draft.account_id:
            self._finish(draft, "cancelled", reason="connection_changed")
            return _fail("draft_stale", draft_id=draft_id)
        return await self._send(adapter, draft)

    async def _send(self, adapter, draft):
        # No await from the state check in `send` to here: a parallel call already sees `started` (or, for a
        # forward, `checking`).
        if draft.kind == "forward":
            draft.state = "checking"
            source_chat_id, message_id, revision = draft.source
            try:
                now = await asyncio.wait_for(adapter.get_message(source_chat_id, message_id), timeout=self._timeout)
            except Exception as exc:
                logger.warning("forward: the source was not read again (%s)", type(exc).__name__)
                now = None
            if now is None or _code(now.get("status")) == "REMOVED" or _revision(now) != revision:
                draft.state = "prepared"
                self._finish(draft, "cancelled", reason="source_changed")
                return _fail("source_changed", draft_id=draft.draft_id)

        def track(state, message_id):
            draft.state = state
            if message_id is not None:
                draft.message_id = message_id
            if state not in ("started", "sent"):
                draft.finished = self._clock()

        if draft.kind == "story":
            path, digest, link = draft.story
            await stories.publish(adapter, self._journal, draft.draft_id, path=path, digest=digest, link=link,
                                  account_id=draft.account_id, timeout=stories.PUBLISH_TIMEOUT, track=track)
            out = self._answer(draft)
            reason = (self._journal.last(draft.draft_id) or {}).get("reason")
            if draft.state == "failed_before_send" and reason in STORY_REASONS:
                out["reason"], out["hint"] = reason, STORY_REASONS[reason]
            return out
        await deliver(adapter, self._journal, draft.draft_id, chat_id=draft.chat_id, text=draft.text,
                      reply_to=draft.reply_to, canonical=draft.canonical, account_id=draft.account_id,
                      timeout=self._timeout, fields={"source": "tool"}, track=track,
                      forward=draft.source[:2] if draft.kind == "forward" else None)
        return self._answer(draft)

    async def outcome(self, args):
        draft_id = args.get("draft_id")
        if not isinstance(draft_id, str):
            return _fail("invalid_arguments")
        draft = self._drafts.get(draft_id)
        if draft is not None:
            self._live(draft)
            found = {"draft_id": draft_id, "state": draft.state, "chat_id": draft.chat_id}
            if draft.message_id is not None:
                found["message_id"] = draft.message_id
        else:
            rec = self._journal.last(draft_id)
            if rec is None or rec.get("source") != "tool":  # the bridge's records are not the agent's
                return _fail("draft_unknown")
            found = {"draft_id": draft_id, "state": rec["state"], "chat_id": rec.get("chat_id")}
            if "max_message_id" in rec:
                found["message_id"] = rec["max_message_id"]
        return {"ok": True, "status": "ok", "draft": found}
