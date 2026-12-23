"""Reading MAX: `me`, `chats`, `history`. The sidecar builds the whitelist of every answer.

Checked live on PyMax 2.5.0 (29-30.11.2026): history comes oldest first and includes the message at
`from_time`; history messages carry no `chat_id`; dialogs have no title (the other person's name is
the title); attachments carry `url` and `token`; users carry `phone`. None of that leaves here.
Paging is by time (`before_ms`): two messages of one chat in the same millisecond at a page edge
could be skipped; we accept that.
"""
import asyncio
import json

LIMIT_BYTES = 48 * 1024
HINTS = {
    "auth_required": "The MAX session needs a person to sign in again in a terminal: `hermes max-messenger stop`, "
                     "`logout`, `login`, `start`, in this order. Tell the user; do not retry.",
    "disconnected": "MAX has not answered for a while; the sidecar tries again every 10 minutes. The user can run "
                    "`hermes max-messenger reconnect` to try now.",
    "reconnecting": "The sidecar is reconnecting to MAX. Try again in a minute.",
    "starting": "The sidecar is connecting to MAX. Try again in a few seconds.",
    "max_timeout": "MAX did not answer in time. Try again later.",
    "invalid_arguments": "Check the arguments: chat_id is an integer from max_chats, before_ms a "
                         "non-negative integer from a previous answer.",
}


def _int(value) -> bool:
    return type(value) is int  # noqa: E721 - bool is not an id


def _code(value):
    value = getattr(value, "value", value)
    return value if value is None or isinstance(value, (int, str)) else str(value)


def _name(user) -> str:
    if not user:
        return None
    for n in user.get("names") or []:
        full = n.get("name") or " ".join(p for p in (n.get("first_name"), n.get("last_name")) if p)
        if full:
            return full
    return None


def forwarded_of(message):
    """The message a message forwards (`link` of type FORWARD), or None."""
    link = message.get("link") or {}
    inner = link.get("message")
    return inner if _code(link.get("type")) == "FORWARD" and isinstance(inner, dict) else None


def all_attaches(message) -> list:
    """The attachments of a message, then those of the message it forwards: the order `attachments` of
    `history` shows and `max_download` counts by (0.7.0)."""
    return list(message.get("attaches") or []) + list((forwarded_of(message) or {}).get("attaches") or [])


def _size(answer) -> int:
    return len(json.dumps(answer, ensure_ascii=False).encode("utf-8"))


def _fail(status, **fields):
    out = {"ok": False, "status": status, **fields}
    if status in HINTS:
        out["hint"] = HINTS[status]
    return out


def _fit(answer, key) -> bool:
    """Drop the oldest items of `answer[key]` until the answer fits; cut the text of a lone item."""
    items = answer[key]
    trimmed = False
    while _size(answer) > LIMIT_BYTES and len(items) > 1:
        items.pop()
        trimmed = True
    if _size(answer) > LIMIT_BYTES and items and items[0].get("text"):
        text = items[0]["text"]
        while _size(answer) > LIMIT_BYTES and text:
            text = text[: int(len(text) * 0.9)]
            items[0]["text"], items[0]["text_truncated"] = text, True
        trimmed = True
    return trimmed


class Reader:
    def __init__(self, conn, *, batch=30, timeout=8.0):
        self._conn = conn
        self._batch = batch
        self._timeout = timeout

    def _adapter(self):
        adapter = self._conn.adapter
        if adapter is None:
            return None, _fail(self._conn.status()["state"])
        return adapter, None

    async def _within_deadline(self, coro):
        """All MAX requests of one operation share one deadline (the tool waits 10 s in total)."""
        return await asyncio.wait_for(coro, timeout=self._timeout)

    @staticmethod
    async def _names(adapter, ids):
        return {u["id"]: _name(u) for u in (await adapter.users(ids) if ids else [])}

    async def me(self, args):
        adapter, refused = self._adapter()
        if refused:
            return refused
        me = adapter.me()
        return {"ok": True, "status": "ok", "account": {"id": me.get("id"), "name": _name(me)}}

    async def chats(self, args):
        before = args.get("before_ms")
        if before is not None and not (_int(before) and before >= 0):
            return _fail("invalid_arguments")
        adapter, refused = self._adapter()
        if refused:
            return refused
        me = adapter.me()
        peers = {}

        async def fetch():
            page = await adapter.fetch_chats(marker=before)
            for c in page:
                if _code(c.get("type")) == "DIALOG":
                    others = [p for p in (c.get("participants") or {}) if p != me.get("id")]
                    peers[c["id"]] = others[0] if others else me.get("id")
            wanted = sorted({p for p in peers.values() if p != me.get("id")})
            return page, await self._names(adapter, wanted)

        try:
            page, names = await self._within_deadline(fetch())
        except asyncio.TimeoutError:
            return _fail("max_timeout")
        names[me.get("id")] = _name(me)
        items = []
        for c in sorted(page, key=lambda c: -(c.get("last_event_time") or 0)):
            item = {"chat_id": c["id"], "type": _code(c.get("type")), "title": c.get("title"),
                    "participants": c.get("participants_count"),
                    "last_message_ms": c.get("last_event_time"), "unread": c.get("new_messages") or 0}
            if c["id"] in peers:
                item["peer_id"] = peers[c["id"]]
                item["title"] = names.get(peers[c["id"]])
            items.append(item)
        answer = {"ok": True, "status": "ok", "chats": items, "incomplete": False, "next_before_ms": None}
        answer["incomplete"] = _fit(answer, "chats")
        if items:
            answer["next_before_ms"] = items[-1]["last_message_ms"]
        return answer

    async def history(self, args):
        chat_id, before = args.get("chat_id"), args.get("before_ms")
        if not _int(chat_id) or (before is not None and not (_int(before) and before >= 0)):
            return _fail("invalid_arguments")
        adapter, refused = self._adapter()
        if refused:
            return refused
        me = adapter.me()
        # One more than a page tells whether older messages exist; one more again because the
        # server returns the message at `before_ms` itself, which the previous page already had.
        want = self._batch + 1 + (1 if before is not None else 0)

        async def fetch():
            raw = await adapter.fetch_history(chat_id, from_time=before, backward=want)
            if before is not None:
                raw = [m for m in raw if m["time"] < before]
            raw.sort(key=lambda m: m["time"], reverse=True)
            senders = sorted({m.get("sender") for m in raw[: self._batch]
                              if _int(m.get("sender")) and m["sender"] != me.get("id")})
            return raw, await self._names(adapter, senders)

        try:
            raw, names = await self._within_deadline(fetch())
        except asyncio.TimeoutError:
            return _fail("max_timeout")
        more = len(raw) > self._batch
        raw = raw[: self._batch]
        names[me.get("id")] = _name(me)
        items = []
        for m in raw:
            link = m.get("link") or {}
            item = {"id": m["id"], "time": m["time"], "from_me": m.get("sender") == me.get("id"),
                    "sender_id": m.get("sender"), "sender_name": names.get(m.get("sender")),
                    "text": m.get("text") or "",
                    "attachments": [_code(a.get("type")) for a in all_attaches(m)]}
            if _code(link.get("type")) == "REPLY" and isinstance(link.get("message"), dict):
                item["reply_to"] = link["message"].get("id")
            forwarded = forwarded_of(m)
            if forwarded is not None:  # what was forwarded is the content; own text is usually empty
                item["forwarded"] = True
                item["text"] = item["text"] or forwarded.get("text") or ""
            items.append(item)
        answer = {"ok": True, "status": "ok", "chat_id": chat_id, "messages": items,
                  "incomplete": False, "next_before_ms": None}
        trimmed = _fit(answer, "messages")
        answer["incomplete"] = more or trimmed
        if answer["incomplete"] and items:
            answer["next_before_ms"] = items[-1]["time"]
        return answer
