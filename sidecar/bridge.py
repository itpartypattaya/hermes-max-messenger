"""The bridge, MAX → one Telegram topic: incoming MAX messages are posted there by the bot of Hermes.

The plugin sends the settings and the bot token through `bridge_configure` (the gateway reads the
token from Hermes secrets); the sidecar keeps the token in memory only, so after a restart the
bridge waits for the plugin. Until then nothing is posted, and what came meanwhile is posted when
the settings arrive (`_catch_up`).

What goes to the topic:
- messages of other people in dialogs, and in the groups listed in `group_ids`; never own
  messages, channels or other groups (PyMax 2.5.0 does not tell muted chats apart);
- plain text (no `parse_mode`), first line "who · where" with names made visible
  (`text.visible`), attachments as marks, cut to Telegram's 4096 UTF-16 units;
- at most `per_minute` posts a rolling minute: when one post is left and more wait, they go out as
  one summary; Telegram's 429 pauses for the time it asks; a refusal (400/401/403/404: wrong chat
  or topic, bot removed, bad token) stops posting until new settings or a new token come;
- turning the bridge on for a topic stores the time (`enabled_at`): the archive is never posted.

A MAX message is marked in `links` only after Telegram took it (or a summary counted it), so a
failure or a crash means it is posted again later, never lost.

After a gap (the sidecar started, MAX reconnected, settings came after a start) the bridge reads the
first page of chats and, in each chat with something newer than it handled, the last `history`
messages. That is bounded on purpose: what lies outside it is not looked for, so the posts follow a
note that messages may be missing.

The log holds codes and counts only: no token, text, name or id of a person.
"""
import asyncio
import logging
import time
from collections import deque

from .contract import TelegramError
from .text import cut_utf16, utf16_len, visible

logger = logging.getLogger("max_messenger.sidecar.bridge")

PER_MINUTE = 20
HISTORY = 30
LIMIT_UTF16 = 4096
CUT_MARK = "\n… [обрезано, полностью — в MAX]"
REFUSED = {400, 401, 403, 404}
MARKS = {"PHOTO": "[фото]", "AUDIO": "[голосовое]", "FILE": "[файл]", "VIDEO": "[видео]",
         "STICKER": "[стикер]", "CONTACT": "[контакт]", "POLL": "[опрос]", "SHARE": "[ссылка]",
         "CALL": "[звонок]"}
SERVICE = {"CONTROL"}            # "X added Y" and the like: not a message of a person
NOT_SHOWN = {"INLINE_KEYBOARD"}  # bot buttons: nothing to read
GAP_NOTE = ("MAX: мост какое-то время не работал. Ниже — сообщения, пришедшие за это время "
            "(до {history} последних в каждом недавнем чате). Могли быть пропуски — проверьте MAX.")
SUMMARY = ("MAX: ещё {count} сообщ. не уместились в ветку (здесь не больше {per_minute} в минуту), "
           "прочитайте их в MAX. От: {who}.")
NO_NAME = "без имени"


def _int(value) -> bool:
    return type(value) is int  # noqa: E721 - bool is not an id


def _code(value):
    value = getattr(value, "value", value)
    return value if value is None or isinstance(value, (int, str)) else str(value)


def _name(user):
    for n in (user or {}).get("names") or []:
        full = n.get("name") or " ".join(p for p in (n.get("first_name"), n.get("last_name")) if p)
        if full:
            return full
    return None


def _parse(args):
    """(settings without the token, token), or None when anything is off."""
    if not isinstance(args, dict) or type(args.get("enabled")) is not bool:
        return None
    if not args["enabled"]:
        return {"enabled": False}, None
    chat_id, thread_id = args.get("chat_id"), args.get("thread_id")
    groups, token = args.get("group_ids", []), args.get("token")
    if not _int(chat_id) or (thread_id is not None and not _int(thread_id)):
        return None
    if not isinstance(groups, list) or not all(_int(g) for g in groups):
        return None
    if not isinstance(token, str) or not 0 < len(token) <= 256 or any(c.isspace() for c in token):
        return None
    return {"enabled": True, "chat_id": chat_id, "thread_id": thread_id, "group_ids": sorted(set(groups))}, token


class Bridge:
    def __init__(self, conn, links, *, telegram_factory, clock=time.time, sleep=asyncio.sleep,
                 per_minute=PER_MINUTE, history=HISTORY, timeout=15.0):
        self._conn = conn
        self.links = links
        self._factory = telegram_factory
        self._clock, self._sleep = clock, sleep
        self._per_minute, self._history, self._timeout = per_minute, history, timeout
        self._settings = None    # None until the plugin sends settings to this process
        self._token = None
        self._client = None
        self._telegram = "ok"    # ok | unavailable | refused
        self._failures = 0
        self._queue = deque()    # {"key": (chat_id, message_id) | None, "time", "text", "who"}
        self._queued = set()
        self._posted = deque()   # times of the posts of the last minute
        self._task = None
        self._chats, self._names = {}, {}

    # -- settings --------------------------------------------------------------------------
    def _on(self) -> bool:
        return bool(self._settings and self._settings["enabled"] and self._client is not None)

    def state(self) -> dict:
        return {"enabled": bool(self._settings and self._settings["enabled"]),
                "token": "set" if self._token else "missing", "telegram": self._telegram,
                "queued": len(self._queue)}

    async def configure(self, args):
        parsed = _parse(args)
        if parsed is None:
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "Bridge settings: enabled (bool); when on, an integer chat_id, thread_id "
                            "(integer or null), group_ids (integers) and the bot token."}
        settings, token = parsed
        was_on = self._on()
        if not settings["enabled"]:
            self._settings = settings
            self.links.put("enabled", "0")
            self._queue.clear()
            self._queued.clear()
            await self._drop_client()
            return {"ok": True, "status": "ok", "bridge": self.state()}
        target = f"{settings['chat_id']}:{settings['thread_id']}"
        if self.links.get("enabled") != "1" or self.links.get("target") != target:
            self.links.put("enabled_at", str(int(self._clock() * 1000)))
            self.links.put("target", target)
            self.links.put("enabled", "1")
            logger.info("bridge: turned on for a topic")
        changed = settings != self._settings or token != self._token
        self._settings = settings
        if token != self._token:
            await self._drop_client()
            self._token, self._client = token, self._factory(token)
        if changed and self._telegram == "refused":
            self._telegram, self._failures = "ok", 0
            logger.info("bridge: new settings, posting again")
        if not was_on:
            await self._catch_up()
        self._kick()
        return {"ok": True, "status": "ok", "bridge": self.state()}

    async def _drop_client(self):
        client, self._client, self._token = self._client, None, None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:  # closing an HTTP session that already broke
                logger.info("bridge: closing the Telegram client failed (%s)", type(exc).__name__)

    # -- incoming --------------------------------------------------------------------------
    def _allowed(self, chat) -> bool:
        kind = _code(chat.get("type"))
        return kind == "DIALOG" or (kind == "CHAT" and chat.get("id") in self._settings["group_ids"])

    @staticmethod
    def _from_person(message, me) -> bool:
        types = {_code(a.get("type")) for a in message.get("attaches") or []}
        return (_int(message.get("sender")) and message["sender"] != me and _int(message.get("time"))
                and not types & SERVICE)

    def _since(self) -> int:
        return int(self.links.get("enabled_at") or 0)

    async def _chat(self, adapter, chat_id):
        if chat_id not in self._chats:
            chat = await asyncio.wait_for(adapter.chat(chat_id), timeout=self._timeout)
            if chat is None:
                return None
            self._chats[chat_id] = chat
        return self._chats[chat_id]

    async def _who(self, adapter, user_id) -> str:
        if user_id not in self._names:
            try:
                users = await asyncio.wait_for(adapter.users([user_id]), timeout=self._timeout)
                self._names[user_id] = next((_name(u) for u in users if u.get("id") == user_id), None)
            except Exception as exc:  # the post still goes, without the name
                logger.warning("bridge: name lookup failed (%s)", type(exc).__name__)
                return NO_NAME
        return visible(self._names[user_id] or NO_NAME)

    async def _item(self, adapter, message, chat) -> dict:
        who = await self._who(adapter, message["sender"])
        if _code(chat.get("type")) == "DIALOG":
            head = f"👤 {who} · личный"
        else:
            head = f"👥 {who} · группа «{visible(chat.get('title') or 'без названия')}»"
        body, attaches = message.get("text") or "", list(message.get("attaches") or [])
        link = message.get("link") or {}
        if _code(link.get("type")) == "FORWARD" and isinstance(link.get("message"), dict):
            body = "[пересланное] " + (link["message"].get("text") or "")
            attaches += link["message"].get("attaches") or []
        marks = " ".join(MARKS.get(_code(a.get("type")), "[вложение]") for a in attaches
                         if _code(a.get("type")) not in NOT_SHOWN)
        text = "\n".join(part for part in (head, body, marks) if part)
        if utf16_len(text) > LIMIT_UTF16:
            text = cut_utf16(text, LIMIT_UTF16 - utf16_len(CUT_MARK)) + CUT_MARK
        return {"key": (chat["id"], message["id"]), "time": message["time"], "text": text, "who": who}

    def _push(self, item):
        if item["key"] is None and any(it["key"] is None for it in self._queue):
            return  # one gap note is enough
        if item["key"] is not None:
            if item["key"] in self._queued or self.links.seen(*item["key"]):
                return
            self._queued.add(item["key"])
        self._queue.append(item)

    async def on_message(self, message):
        """A live message from the adapter (`model_dump()` with `chat_id`)."""
        try:
            adapter = self._conn.adapter
            if not self._on() or adapter is None or not isinstance(message, dict):
                return
            chat_id, message_id = message.get("chat_id"), message.get("id")
            if not (_int(chat_id) and _int(message_id)) or (chat_id, message_id) in self._queued:
                return
            if self.links.seen(chat_id, message_id) or not self._from_person(message, adapter.me().get("id")):
                return
            if message["time"] <= self._since():
                return
            chat = await self._chat(adapter, chat_id)
            if chat is None or not self._allowed(chat):
                return
            self._push(await self._item(adapter, message, chat))
            self._kick()
        except Exception as exc:  # the catch-up after the next gap picks it up
            logger.warning("bridge: an incoming message was not queued (%s)", type(exc).__name__)

    async def on_ready(self):
        """A new MAX connection: post what came while there was none."""
        if self._on():
            await self._catch_up()
            self._kick()

    async def _catch_up(self):
        adapter = self._conn.adapter
        if not self._on() or adapter is None:
            return
        since = self._since()
        me = adapter.me().get("id")
        try:
            chats = await asyncio.wait_for(adapter.fetch_chats(), timeout=self._timeout)
        except Exception as exc:
            logger.warning("bridge: catching up failed to list chats (%s)", type(exc).__name__)
            return
        found = []
        for chat in chats:
            if not _int(chat.get("id")) or not self._allowed(chat):
                continue
            if (chat.get("last_event_time") or 0) <= max(since, self.links.last_time(chat["id"]) or 0):
                continue
            try:
                raw = await asyncio.wait_for(adapter.fetch_history(chat["id"], backward=self._history),
                                             timeout=self._timeout)
            except Exception as exc:
                logger.warning("bridge: catching up failed to read a chat (%s)", type(exc).__name__)
                continue
            self._chats.setdefault(chat["id"], chat)
            for m in raw:
                m = {**m, "chat_id": chat["id"]}
                if (_int(m.get("id")) and self._from_person(m, me) and m["time"] > since
                        and (chat["id"], m["id"]) not in self._queued and not self.links.seen(chat["id"], m["id"])):
                    found.append((m, chat))
        if not found:
            return
        found.sort(key=lambda pair: pair[0]["time"])
        self._push({"key": None, "time": None, "text": GAP_NOTE.format(history=self._history), "who": None})
        for m, chat in found:
            self._push(await self._item(adapter, m, chat))
        logger.info("bridge: catching up %d messages from %d chats", len(found), len({c["id"] for _, c in found}))

    # -- posting ---------------------------------------------------------------------------
    def _kick(self):
        if self._queue and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._pump())

    async def idle(self):
        """Wait until the queue is posted, or posting stopped (refused, no client)."""
        while self._task is not None and not self._task.done():
            await asyncio.shield(self._task)

    async def _post(self, text):
        """One attempt; the Telegram message id, or None after the pause the failure calls for."""
        s = self._settings
        try:
            message_id = await asyncio.wait_for(
                self._client.send_message(s["chat_id"], text, thread_id=s["thread_id"]), timeout=self._timeout)
        except TelegramError as exc:
            if exc.status == 429:
                logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                return None
            if exc.status in REFUSED:
                self._telegram = "refused"
                logger.warning("bridge: telegram refused the post (%s); waiting for new settings", exc.status)
                return None
            return await self._backoff(exc.status)
        except Exception as exc:  # a timeout, or the client failed in a way it should not
            return await self._backoff(type(exc).__name__)
        self._telegram, self._failures = "ok", 0
        self._posted.append(self._clock())
        return message_id

    async def _backoff(self, why):
        self._telegram, self._failures = "unavailable", self._failures + 1
        pause = min(2 ** (self._failures - 1), 60)
        logger.warning("bridge: telegram unavailable (%s), retry in %s s", why, pause)
        await self._sleep(pause)
        return None

    async def _pump(self):
        while self._queue and self._on() and self._telegram != "refused":
            now = self._clock()
            while self._posted and self._posted[0] <= now - 60:
                self._posted.popleft()
            room = self._per_minute - len(self._posted)
            if room <= 0:
                await self._sleep(self._posted[0] + 60 - now)
                continue
            if room == 1 and len(self._queue) > 1:
                await self._post_summary()
                continue
            item = self._queue[0]
            message_id = await self._post(item["text"])
            if message_id is None:
                continue
            self._queue.popleft()
            if item["key"] is not None:
                self._queued.discard(item["key"])
                self.links.mark(*item["key"], item["time"], tg_chat_id=self._settings["chat_id"],
                                tg_message_id=message_id)

    async def _post_summary(self):
        items = list(self._queue)
        messages = [it for it in items if it["key"] is not None]
        who = list(dict.fromkeys(it["who"] for it in messages))
        text = SUMMARY.format(count=len(messages), per_minute=self._per_minute,
                              who=", ".join(who[:5]) + (" и другие" if len(who) > 5 else ""))
        if await self._post(cut_utf16(text, LIMIT_UTF16)) is None:
            return
        done = {id(it) for it in items}
        self._queue = deque(it for it in self._queue if id(it) not in done)
        for it in messages:
            self._queued.discard(it["key"])
            self.links.mark(*it["key"], it["time"])
        logger.info("bridge: %d messages went into a summary", len(messages))

    async def close(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        await self._drop_client()
        self.links.close()
