"""The bridge between MAX and one Telegram topic, posted to by the bot of Hermes.

MAX → topic: incoming MAX messages are posted there. Topic → MAX: a reply there to a bridge post
goes back to MAX (`reply`, called by the plugin's dispatch hook). A reply that is a command
(`!скрыть`, `!блок`, `!вернуть`) hides a sender from the topic or shows them again (`command`).

The plugin sends the settings and the bot token through `bridge_configure` (the gateway reads the
token from Hermes secrets); the sidecar keeps the token in memory only, so after a restart the
bridge waits for the plugin. Until then nothing is posted, and what came meanwhile is posted when
the settings arrive (`_catch_up`).

What goes to the topic:
- messages of other people in dialogs, and in the groups listed in `group_ids`; never own
  messages, channels or other groups (PyMax 2.5.0 does not tell muted chats apart), never senders
  hidden with `!скрыть` (their messages are marked handled, so they do not come back later);
- plain text (no `parse_mode`), first line "who · where" with names made visible
  (`text.visible`), attachments as marks, cut to Telegram's 4096 UTF-16 units;
- a voice message as a Telegram voice message (MAX gives OGG/Opus, `duration` in ms), the same first
  line and its length as the caption (1024 units at most). The file is fetched only right before its
  post, never for a summary. Any trouble with it (not fetched, not taken by Telegram, slow) posts the
  text version instead, which says where to listen: one file never stops the bridge;
- a contact as its name, plus its phone number only with `contact_phone` (the owner's choice; MAX
  puts the number into the attachment itself); the vCard never;
- at most `per_minute` posts a rolling minute: when one post is left and more wait, they go out as
  one summary; Telegram's 429 pauses for the time it asks; a refusal (400/401/403/404 on a text: wrong
  chat or topic, bot removed, bad token) stops posting until new settings or a new token come;
- turning the bridge on for a topic stores the time (`enabled_at`): the archive is never posted.

A MAX message is marked in `links` only after Telegram took it (or a summary counted it), so a
failure or a crash means it is posted again later, never lost. Every other post of the bot (gap note,
summary, answers) is remembered too, so the hook keeps replies to any of them away from the model.

After a gap (the sidecar started, MAX reconnected, settings came after a start) the bridge reads the
first page of chats and, in each chat with something newer than it handled, the last `history`
messages. That is bounded on purpose: what lies outside it is not looked for, so the posts follow a
note that messages may be missing.

A reply in the topic (`reply`): the plugin's hook has checked who wrote it; here it is matched to
its MAX message through `links`, written to the send journal as `accepted` (keyed by the Telegram
message, so a second delivery sends nothing) and answered at once; it is sent afterwards, one at a
time, through `send.deliver`, the same path as agent sends. The outcome goes on the person's reply:
a reaction when MAX has the message as sent (a bot may react only with emoji of a fixed Bot API list,
✅ is not among them), else a short answer (⚠️ / ❓ / ❌). Only text goes to MAX, and never a text
with a line that starts with "!" (a command the hook did not take, maybe glued to a reply). The text of a reply lives in memory only;
replies a crash cut are answered after the restart from the journal (`notices`), once the bridge has
its token again.

A command (`command`): the sender of the post replied to (kept in `links`; for posts of 0.3.0 asked
from MAX, briefly) is hidden or shown, once per Telegram message; the answer goes on the command.
Nothing is sent to MAX and nothing is blocked there.

The log holds codes and counts only: no token, text, name, number, file URL or id of a person.
"""
import asyncio
import logging
import time
from collections import deque

from .contract import TelegramError
from .media import fetch as fetch_file
from .send import deliver
from .text import cut_utf16, utf16_len, visible

logger = logging.getLogger("max_messenger.sidecar.bridge")

PER_MINUTE = 20
HISTORY = 30
LIMIT_UTF16 = 4096
LIMIT_CAPTION = 1024
CUT_MARK = "\n… [обрезано, полностью — в MAX]"
REFUSED = {400, 401, 403, 404}
MARKS = {"PHOTO": "[фото]", "AUDIO": "[голосовое]", "FILE": "[файл]", "VIDEO": "[видео]",
         "STICKER": "[стикер]", "CONTACT": "[контакт]", "POLL": "[опрос]", "SHARE": "[ссылка]",
         "CALL": "[звонок]"}
SERVICE = {"CONTROL"}            # "X added Y" and the like: not a message of a person
NOT_SHOWN = {"INLINE_KEYBOARD"}  # bot buttons: nothing to read
VOICE_LINE = "🎤 голосовое {length}"
VOICE_AS_TEXT = "[голосовое {length} — сюда не загрузилось, слушайте в MAX]"
CONTACT_LINE = "📇 Контакт: {name}"
NO_NUMBER = " (номер MAX не отдал)"
MEDIA_TIMEOUT = 90.0  # fetching (30 s) and uploading (60 s) one voice message
GAP_NOTE = ("MAX: мост какое-то время не работал. Ниже — сообщения, пришедшие за это время "
            "(до {history} последних в каждом недавнем чате). Могли быть пропуски — проверьте MAX.")
SUMMARY = ("MAX: ещё {count} сообщ. не уместились в ветку (здесь не больше {per_minute} в минуту), "
           "прочитайте их в MAX. От: {who}.")
NO_NAME = "без имени"
SEND_TIMEOUT = 8.0
SENDER_TIMEOUT = 1.0  # asking MAX whose old post it is, inside the hook's 2 s
SENT_REACTION = "👍"
DO_NOT_REPEAT = " Не отправляйте повторно — посмотрите чат в MAX."
ANSWERS = {
    "sent_verified": "✅ Отправлено в MAX.",  # when the reaction could not be set
    "sent_unverified": "⚠️ Ушло в MAX, но проверить не удалось." + DO_NOT_REPEAT,
    "unknown": "❓ Неизвестно, дошло ли сообщение до MAX." + DO_NOT_REPEAT,
}
NOT_SENT = {  # failed_before_send, by reason
    "max_refused": "❌ Не отправлено: MAX не принял сообщение.",
    "not_text": "❌ Не отправлено: через мост в MAX уходит только текст.",
    "max_unavailable": "❌ Не отправлено: MAX сейчас не подключён. Ответьте ещё раз позже.",
    "restart": "❌ Не отправлено: мост перезапускался. Ответьте ещё раз.",
    "command": "❌ Не отправлено: сообщения, которые начинаются с «!», в MAX не уходят — это команды моста.",
}
UNDO = " Вернуть — «!вернуть» ответом на это сообщение."
SAID = {  # answers to commands
    ("hide", "changed"): "🚫 {who}: сообщения больше не будут приходить в мост. В MAX ничего не изменилось." + UNDO,
    ("hide", "unchanged"): "🚫 {who}: уже скрыт(а) из моста." + UNDO,
    ("unhide", "changed"): "✅ {who}: сообщения снова приходят в мост — только новые, пришедшие за время "
                           "скрытия остались в MAX.",
    ("unhide", "unchanged"): "✅ {who}: и так не скрыт(а) из моста.",
    "block": " Заблокировать в самом MAX — вручную, в приложении: мост этого не делает.",
    "not_a_bridge_message": "❓ Это не пост моста — команда ничего не изменила. Ответьте ею на сообщение из MAX.",
    "unknown_sender": "❓ Не удалось понять, чьё это сообщение, — команда ничего не изменила. Ответьте ею на "
                      "более свежее сообщение этого человека.",
}
COMMANDS = {"hide", "unhide"}
REPLY_FIELDS = ("tg_chat_id", "tg_message_id", "reply_to")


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


def _seconds(duration_ms):
    return round(duration_ms / 1000) if _int(duration_ms) and duration_ms >= 0 else None


def _length(seconds):
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds is not None else ""


def _why(exc):
    return getattr(exc, "status", None) or getattr(exc, "code", None) or type(exc).__name__


def _fit(lines, limit):
    text = "\n".join(line for line in lines if line)
    if utf16_len(text) > limit:
        text = cut_utf16(text, limit - utf16_len(CUT_MARK)) + CUT_MARK
    return text


def _parse(args):
    """(settings without the token, token), or None when anything is off."""
    if not isinstance(args, dict) or type(args.get("enabled")) is not bool:
        return None
    if not args["enabled"]:
        return {"enabled": False}, None
    chat_id, thread_id = args.get("chat_id"), args.get("thread_id")
    groups, token = args.get("group_ids", []), args.get("token")
    contact_phone = args.get("contact_phone", False)
    if not _int(chat_id) or (thread_id is not None and not _int(thread_id)):
        return None
    if not isinstance(groups, list) or not all(_int(g) for g in groups) or type(contact_phone) is not bool:
        return None
    if not isinstance(token, str) or not 0 < len(token) <= 256 or any(c.isspace() for c in token):
        return None
    return {"enabled": True, "chat_id": chat_id, "thread_id": thread_id, "group_ids": sorted(set(groups)),
            "contact_phone": contact_phone}, token


class Bridge:
    def __init__(self, conn, links, *, telegram_factory, journal=None, notices=(), clock=time.time,
                 sleep=asyncio.sleep, per_minute=PER_MINUTE, history=HISTORY, timeout=15.0, fetch_media=fetch_file):
        self._conn = conn
        self.links = links
        self._journal = journal
        # records of bridge replies a restart closed: answered once a Telegram client exists
        self._notices = [r for r in notices if r and r.get("source") == "bridge"
                         and _int(r.get("tg_chat_id")) and _int(r.get("tg_message_id"))]
        # {"key", "ids", "text", "reply_to"} to send, {"report": record}, or {"say", "reply_to", ...}
        self._replies = deque()
        self._reply_task = None
        self._factory = telegram_factory
        self._fetch = fetch_media
        self._clock, self._sleep = clock, sleep
        self._per_minute, self._history, self._timeout = per_minute, history, timeout
        self._settings = None    # None until the plugin sends settings to this process
        self._token = None
        self._client = None
        self._telegram = "ok"    # ok | unavailable | refused
        self._failures = 0
        # {"key": (chat_id, message_id) | None, "time", "text", "who", "sender", "voice": None | {...}}
        self._queue = deque()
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
                "queued": len(self._queue), "hidden": self.links.hidden_count()}

    async def configure(self, args):
        parsed = _parse(args)
        if parsed is None:
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "Bridge settings: enabled (bool); when on, an integer chat_id, thread_id "
                            "(integer or null), group_ids (integers), contact_phone (bool, optional) and "
                            "the bot token."}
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
        if self._notices:
            self._replies.extend({"report": r} for r in self._notices)
            self._notices = []
            self._kick_replies()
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

    def _leave_out(self, chat_id, message) -> bool:
        """A message of a hidden sender: marked handled (so no catch-up brings it back), not posted."""
        if not self.links.is_hidden(message["sender"]):
            return False
        self.links.mark(chat_id, message["id"], message["time"], sender_id=message["sender"])
        return True

    async def _chat(self, adapter, chat_id):
        if chat_id not in self._chats:
            chat = await asyncio.wait_for(adapter.chat(chat_id), timeout=self._timeout)
            if chat is None:
                return None
            self._chats[chat_id] = chat
        return self._chats[chat_id]

    async def _who(self, adapter, user_id) -> str:
        if user_id not in self._names:
            if adapter is None:
                return NO_NAME
            try:
                users = await asyncio.wait_for(adapter.users([user_id]), timeout=self._timeout)
                self._names[user_id] = next((_name(u) for u in users if u.get("id") == user_id), None)
            except Exception as exc:  # the post still goes, without the name
                logger.warning("bridge: name lookup failed (%s)", type(exc).__name__)
                return NO_NAME
        return visible(self._names[user_id] or NO_NAME)

    def _contact(self, attach) -> str:
        full = " ".join(p for p in (attach.get("first_name"), attach.get("last_name")) if isinstance(p, str) and p)
        line = CONTACT_LINE.format(name=visible(full or attach.get("name") or NO_NAME))
        if not self._settings.get("contact_phone"):
            return line
        phone = attach.get("phone")
        if isinstance(phone, (str, int)) and not isinstance(phone, bool) and str(phone).strip():
            return f"{line} · {visible(str(phone).strip())}"
        return line + NO_NUMBER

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
        voice = next((a for a in attaches if _code(a.get("type")) == "AUDIO" and isinstance(a.get("url"), str)), None)
        contacts = [self._contact(a) for a in attaches if _code(a.get("type")) == "CONTACT"]
        marks = " ".join(MARKS.get(_code(a.get("type")), "[вложение]") for a in attaches
                         if a is not voice and _code(a.get("type")) not in NOT_SHOWN | {"CONTACT"})
        item = {"key": (chat["id"], message["id"]), "time": message["time"], "who": who,
                "sender": message["sender"], "voice": None}
        if voice is None:
            item["text"] = _fit([head, body, *contacts, marks], LIMIT_UTF16)
            return item
        seconds = _seconds(voice.get("duration"))
        length = _length(seconds)
        as_text = VOICE_AS_TEXT.format(length=length).replace("  ", " ")  # no length: no double space
        item["text"] = _fit([head, body, *contacts, marks, as_text], LIMIT_UTF16)
        item["voice"] = {"url": voice["url"], "seconds": seconds,
                         "caption": _fit([head, VOICE_LINE.format(length=length).rstrip(), body, *contacts, marks],
                                         LIMIT_CAPTION)}
        return item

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
            if chat is None or not self._allowed(chat) or self._leave_out(chat_id, message):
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
                        and (chat["id"], m["id"]) not in self._queued and not self.links.seen(chat["id"], m["id"])
                        and not self._leave_out(chat["id"], m)):
                    found.append((m, chat))
        if not found:
            return
        found.sort(key=lambda pair: pair[0]["time"])
        self._push({"key": None, "time": None, "text": GAP_NOTE.format(history=self._history), "who": None,
                    "sender": None, "voice": None})
        for m, chat in found:
            self._push(await self._item(adapter, m, chat))
        logger.info("bridge: catching up %d messages from %d chats", len(found), len({c["id"] for _, c in found}))

    def _drop_hidden(self):
        """Take messages of hidden senders out of the queue (marked handled); a gap note left alone goes too.
        Run by the pump when such a message comes up, and before a summary: a command only marks the sender."""
        keep = deque()
        for it in self._queue:
            if it["sender"] is not None and self.links.is_hidden(it["sender"]):
                self._queued.discard(it["key"])
                self.links.mark(*it["key"], it["time"], sender_id=it["sender"])
            else:
                keep.append(it)
        if all(it["key"] is None for it in keep):
            keep.clear()
        self._queue = keep

    # -- posting ---------------------------------------------------------------------------
    def _kick(self):
        if self._queue and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._pump())

    async def idle(self):
        """Wait until the queues are done, or posting stopped (refused, no client)."""
        while True:
            running = [t for t in (self._task, self._reply_task) if t is not None and not t.done()]
            if not running:
                return
            await asyncio.shield(running[0])

    def _took(self):
        self._telegram, self._failures = "ok", 0
        self._posted.append(self._clock())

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
        self._took()
        return message_id

    async def _post_voice(self, item):
        """The voice message, or its text version when anything about the file goes wrong."""
        voice, s = item["voice"], self._settings
        try:
            data = await asyncio.wait_for(self._fetch(voice["url"]), timeout=MEDIA_TIMEOUT)
        except Exception as exc:
            logger.warning("bridge: a voice message went as text, not fetched (%s)", _why(exc))
            return await self._post(item["text"])
        try:
            message_id = await asyncio.wait_for(
                self._client.send_voice(s["chat_id"], data, voice["caption"], thread_id=s["thread_id"],
                                        duration=voice["seconds"]), timeout=MEDIA_TIMEOUT)
        except TelegramError as exc:
            if exc.status == 429:
                logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                return None
            logger.warning("bridge: a voice message went as text, not taken (%s)", exc.status)
            return await self._post(item["text"])
        except Exception as exc:
            logger.warning("bridge: a voice message went as text, not taken (%s)", type(exc).__name__)
            return await self._post(item["text"])
        self._took()
        return message_id

    async def _backoff(self, why):
        self._telegram, self._failures = "unavailable", self._failures + 1
        pause = min(2 ** (self._failures - 1), 60)
        logger.warning("bridge: telegram unavailable (%s), retry in %s s", why, pause)
        await self._sleep(pause)
        return None

    def _remove(self, item):
        if self._queue and self._queue[0] is item:
            self._queue.popleft()
        else:  # the queue changed meanwhile (a command dropped messages of a hidden sender)
            self._queue = deque(it for it in self._queue if it is not item)

    async def _pump(self):
        while self._queue and self._on() and self._telegram != "refused":
            now = self._clock()
            while self._posted and self._posted[0] <= now - 60:
                self._posted.popleft()
            room = self._per_minute - len(self._posted)
            if room <= 0:
                await self._sleep(self._posted[0] + 60 - now)
                continue
            item = self._queue[0]
            if item["sender"] is not None and self.links.is_hidden(item["sender"]):
                self._drop_hidden()
                continue
            if room == 1 and len(self._queue) > 1:
                await self._post_summary()
                continue
            message_id = await (self._post_voice(item) if item["voice"] else self._post(item["text"]))
            if message_id is None:
                continue
            self._remove(item)
            if item["key"] is not None:
                self._queued.discard(item["key"])
                self.links.mark(*item["key"], item["time"], tg_chat_id=self._settings["chat_id"],
                                tg_message_id=message_id, sender_id=item["sender"])
            else:
                self.links.post(self._settings["chat_id"], message_id)

    async def _post_summary(self):
        self._drop_hidden()
        items = list(self._queue)
        messages = [it for it in items if it["key"] is not None]
        if not messages:
            return
        who = list(dict.fromkeys(it["who"] for it in messages))
        text = SUMMARY.format(count=len(messages), per_minute=self._per_minute,
                              who=", ".join(who[:5]) + (" и другие" if len(who) > 5 else ""))
        message_id = await self._post(cut_utf16(text, LIMIT_UTF16))
        if message_id is None:
            return
        self.links.post(self._settings["chat_id"], message_id)
        done = {id(it) for it in items}
        self._queue = deque(it for it in self._queue if id(it) not in done)
        for it in messages:
            self._queued.discard(it["key"])
            self.links.mark(*it["key"], it["time"], sender_id=it["sender"])
        logger.info("bridge: %d messages went into a summary", len(messages))

    # -- replies from the topic ------------------------------------------------------------
    async def reply(self, args):
        """A reply in the topic, from the plugin's hook: `accepted` (sent afterwards) or why not."""
        if (not isinstance(args, dict) or not all(_int(args.get(k)) for k in REPLY_FIELDS)
                or not isinstance(args.get("text"), str) or type(args.get("media")) is not bool):
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "tg_chat_id, tg_message_id, reply_to (integers), text (string), media (bool)."}
        if not self._on():
            return {"ok": False, "status": "bridge_not_ready",
                    "hint": "The sidecar has no bridge settings yet; the plugin hands them over."}
        tg_chat_id, tg_message_id = args["tg_chat_id"], args["tg_message_id"]
        key = f"tg:{tg_chat_id}:{tg_message_id}"
        if self._journal.last(key) is not None:
            return {"ok": True, "status": "duplicate"}
        target = self.links.lookup(tg_chat_id, args["reply_to"])
        if target is None:
            return {"ok": True, "status": "not_a_bridge_message"}
        ids = {"source": "bridge", "chat_id": target["max_chat_id"], "tg_chat_id": tg_chat_id,
               "tg_message_id": tg_message_id}
        if any(line.lstrip().startswith("!") for line in args["text"].splitlines()):
            return self._refuse(key, ids, "command")
        if args["media"] or not args["text"].strip():
            return self._refuse(key, ids, "not_text")
        if self._conn.adapter is None:
            return self._refuse(key, ids, "max_unavailable")
        self._journal.record(key, "accepted", **ids)
        self._replies.append({"key": key, "ids": ids, "text": args["text"], "reply_to": target["max_message_id"]})
        self._kick_replies()
        return {"ok": True, "status": "accepted"}

    def _refuse(self, key, ids, reason):
        self._replies.append({"report": self._journal.record(key, "failed_before_send", reason=reason, **ids)})
        self._kick_replies()
        return {"ok": True, "status": "refused", "reason": reason}

    # -- commands from the topic -----------------------------------------------------------
    async def command(self, args):
        """`!скрыть` / `!блок` (hide) or `!вернуть` (unhide) as a reply to a post of the bot, from the
        plugin's hook: `done`, `duplicate`, or why nothing changed. Answered in the topic afterwards."""
        if (not isinstance(args, dict) or not all(_int(args.get(k)) for k in REPLY_FIELDS)
                or args.get("command") not in COMMANDS or type(args.get("block")) is not bool):
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "tg_chat_id, tg_message_id, reply_to (integers), command (hide|unhide), block (bool)."}
        if not self._on():
            return {"ok": False, "status": "bridge_not_ready",
                    "hint": "The sidecar has no bridge settings yet; the plugin hands them over."}
        tg_chat_id, tg_message_id, hide = args["tg_chat_id"], args["tg_message_id"], args["command"] == "hide"
        target = self.links.sender_of(tg_chat_id, args["reply_to"])
        if target is None:
            return self._answer(tg_message_id, "not_a_bridge_message")
        sender = target["sender_id"]
        if sender is None and target["max_chat_id"] is not None:
            sender = await self._sender_from_max(target["max_chat_id"], target["max_message_id"])
        if not _int(sender):
            return self._answer(tg_message_id, "unknown_sender")
        outcome = self.links.apply(tg_chat_id, tg_message_id, sender, hide)
        if outcome == "duplicate":
            return {"ok": True, "status": "duplicate"}
        logger.info("bridge: a sender %s (%s)", "hidden" if hide else "shown", outcome)
        text = SAID[(args["command"], outcome)] + (SAID["block"] if hide and args["block"] else "")
        self._replies.append({"say": text, "sender": sender, "reply_to": tg_message_id})
        self._kick_replies()
        return {"ok": True, "status": "done"}

    def _answer(self, reply_to, status):
        self._replies.append({"say": SAID[status], "sender": None, "reply_to": reply_to})
        self._kick_replies()
        return {"ok": True, "status": status}

    async def _sender_from_max(self, chat_id, message_id):
        adapter = self._conn.adapter
        if adapter is None:
            return None
        try:
            message = await asyncio.wait_for(adapter.get_message(chat_id, message_id), timeout=SENDER_TIMEOUT)
        except Exception as exc:
            logger.warning("bridge: asking MAX whose post it is failed (%s)", type(exc).__name__)
            return None
        return message.get("sender") if isinstance(message, dict) else None

    async def _say(self, job):
        if not self._on():
            logger.info("bridge: an answer was not shown (bridge off)")
            return
        text = job["say"]
        if job["sender"] is not None:
            text = text.format(who=await self._who(self._conn.adapter, job["sender"]))
        chat_id = self._settings["chat_id"]
        message_id = await asyncio.wait_for(
            self._client.send_message(chat_id, text, thread_id=self._settings["thread_id"], reply_to=job["reply_to"]),
            timeout=self._timeout)
        self.links.post(chat_id, message_id, sender_id=job["sender"])

    # -- answers in the topic --------------------------------------------------------------
    def _kick_replies(self):
        if self._replies and (self._reply_task is None or self._reply_task.done()):
            self._reply_task = asyncio.get_running_loop().create_task(self._answer_replies())

    async def _answer_replies(self):
        while self._replies:
            job = self._replies.popleft()
            try:
                if "say" in job:
                    await self._say(job)
                else:
                    await self._report(job.get("report") or await self._send_reply(job))
            except Exception as exc:  # the journal has the outcome; only the answer in the topic is lost
                logger.warning("bridge: a reply was not answered (%s)", _why(exc))

    async def _send_reply(self, job):
        key, ids = job["key"], job["ids"]
        adapter = self._conn.adapter
        if adapter is None:
            return self._journal.record(key, "failed_before_send", reason="max_unavailable", **ids)
        fields = {k: ids[k] for k in ("source", "tg_chat_id", "tg_message_id")}
        await deliver(adapter, self._journal, key, chat_id=ids["chat_id"], text=job["text"],
                      reply_to=job["reply_to"], canonical=adapter.canonical(job["text"]),
                      account_id=self._conn.status()["account_id"], timeout=SEND_TIMEOUT, fields=fields,
                      label="bridge reply")
        record = self._journal.last(key)
        logger.info("bridge: a reply went to MAX (%s)", record["state"])
        return record

    async def _report(self, record):
        """The outcome on the person's reply: a reaction when sent, else a short answer to it."""
        if not self._on():
            logger.info("bridge: an outcome was not shown (bridge off)")
            return
        chat_id, message_id, state = record["tg_chat_id"], record["tg_message_id"], record["state"]
        if state == "sent_verified":
            try:
                await asyncio.wait_for(self._client.set_reaction(chat_id, message_id, SENT_REACTION),
                                       timeout=self._timeout)
                return
            except Exception as exc:  # reactions off in the chat, or Telegram away: say it in words
                logger.warning("bridge: reaction failed (%s)", _why(exc))
        text = ANSWERS.get(state) or NOT_SENT.get(record.get("reason"), NOT_SENT["max_refused"])
        try:
            answer_id = await asyncio.wait_for(
                self._client.send_message(chat_id, text, thread_id=self._settings["thread_id"], reply_to=message_id),
                timeout=self._timeout)
            if _int(answer_id):
                self.links.post(chat_id, answer_id)
        except Exception as exc:
            logger.warning("bridge: an outcome was not posted (%s)", _why(exc))

    async def close(self):
        for task in (self._task, self._reply_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        await self._drop_client()
        self.links.close()
