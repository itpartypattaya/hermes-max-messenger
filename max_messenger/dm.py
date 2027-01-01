"""The bridge hook in a direct chat with the bot (0.5.0): one topic per MAX chat.

`bridge.chat_id` positive means the bridge lives in the direct chat of that person with the bot. The
sidecar opens a topic there for each MAX chat (`topics` in `bridge.db`); every other topic of the
chat is the person's own conversation with the agent. For a message of that chat, whatever
`bridge.enabled` says:
- in a bridge topic (current, or one the bridge replaced) → `skip`: it never reaches the model. What
  the person sent goes to the sidecar (`bridge_say`), or the person gets a short answer why not;
- a reply quoting a message from MAX (a bridge post, or anything from a bridge topic), typed anywhere
  else → `skip`, so the quote never reaches the model either;
- `bridge.db` missing, unreadable or without `topics` → `skip` for every topic of the chat (the hook
  cannot tell a bridge topic from an own one), and for a reply anywhere; the chat without a topic
  and without a reply flows on;
- anything else → None, the agent answers as usual.
Everything after the chat matched runs inside `try`: Hermes hands a message to the model when a hook
raises, so a failure answers `skip` for a message in a topic or with a reply.

What goes to MAX is the person's own message (`raw_message`), not what the Telegram adapter of Hermes
0.23.4 made of it: a reply to a post with media gets that media into `media_urls` and a note with a
cache path into the text; a document gets its text put in front of the caption (the caption alone
kept in `_telegram_caption_text`); a text sent right before a photo is joined to the photo's caption
(the event is the photo); texts sent close together are glued into one event whose `raw_message` is
the first, with all typed texts in `_telegram_typed_text`; photos sent close together are glued too,
without an album id. Answers of the hook go to the topic the person wrote in, never to the chat
without a topic. Two things of the adapter are done here too, so its text and the message can be compared:
a word with a link behind it becomes "word (https://…)", which is also what goes to MAX (`own_text`).
"""
from pathlib import Path

from ..sidecar import links

BRIDGE_DB = "bridge.db"
CALL_TIMEOUT = 2.0
SKIP = {"action": "skip", "reason": "max_bridge"}
TYPED_ATTR = "_telegram_typed_text"
CAPTION_ATTR = "_telegram_caption_text"
SENDABLE = ("photo", "document", "video", "voice", "audio")
NOT_SENDABLE = ("sticker", "video_note", "animation", "contact", "location", "venue", "poll", "dice", "game")
MEDIA = SENDABLE + NOT_SENDABLE
COMMANDS = {"!скрыть": ("hide", False), "!блок": ("hide", True), "!вернуть": ("unhide", False),
            "!удалить": ("delete", False)}
TAKEN = {"accepted", "duplicate", "refused", "not_a_bridge_thread"}
COMMAND_TAKEN = {"done", "duplicate", "unknown_sender", "not_a_bridge_message",  # the sidecar answers these itself
                 "accepted", "not_own_message", "not_sent", "already_deleted", "delete_busy", "still_sending",
                 "not_verified"}
DELETE_UNKNOWN = ("⚠️ Неизвестно, принял ли мост «!удалить»: проверьте в приложении MAX, удалено ли сообщение, "
                  "прежде чем повторять.")

UNAVAILABLE = "❌ Сообщение не обработано: служебная база недоступна. Повторите через минуту."
NO_TOPICS = ("❌ Сообщение не обработано: в папке плагина нет базы моста в MAX, и не видно, какие ветки этого чата — его. "
             "База появится, когда мост запустится. Команды в терминале на машине Hermes, по очереди:\n"
             "hermes max-messenger stop\nhermes max-messenger start")
NO_TOPICS_OFF = NO_TOPICS + ("\nМост в настройках выключен, но в bridge.chat_id указан этот чат. Если веток моста здесь "
                             "никогда не было, вместо запуска можно убрать bridge.chat_id.")
DISABLED = "❌ Мост в MAX выключен, сообщение не ушло."
REPLACED = "❌ Эта ветка заменена новой: пишите собеседнику в новой ветке. Отсюда в MAX ничего не ушло."
QUOTED_MAX = "ℹ️ Это ответ на сообщение из MAX — ассистент его не получил. Отвечайте человеку в его ветке."
HINT = ("❓ Сообщения с «!» в MAX не уходят. Команды — ответом на сообщение человека: !скрыть — больше не "
        "показывать его в мосте, !вернуть — показывать снова; ответом на своё сообщение: !удалить — удалить его "
        "в MAX у всех.")
SLASH = "ℹ️ Команды ассистента — в его темах. Отсюда в MAX ничего не ушло."
NOT_THIS = "❌ Такое в MAX не уходит (стикеры, кружки, гифки, контакты, геопозиция, опросы)."
ONE_BY_ONE = "❌ Не отправлено: несколько сообщений или файлов склеились. Отправьте их по одному."
FORWARD_GLUED = "❌ Не отправлено: пересылайте по одному сообщению, без комментария."
COPY = "❌ Сообщение бота не пересылается в MAX: скопируйте текст и отправьте его."
OTHER_CHAT = "❌ Не отправлено: это цитата из переписки с другим человеком."
UNREADABLE = "❌ Не отправлено: не получилось разобрать сообщение. Отправьте его ещё раз отдельно."
NOT_SENT = "❌ Не отправлено: мост в MAX сейчас не работает. Повторите позже."
NOT_READY = "❌ Не отправлено: мост в MAX ещё запускается. Повторите через минуту."
FIX = {  # what waiting does not mend, by the status of the request to the sidecar
    "sidecar_down": "мост в MAX не запущен. Запустить — команда в терминале на машине Hermes:\n"
                    "hermes max-messenger start",
    "sidecar_incompatible": "плагин обновлён, а мост ещё работает в прежней версии. Команды в терминале на машине "
                            "Hermes, по очереди:\nhermes max-messenger stop\nhermes max-messenger start",
}
UNKNOWN = "⚠️ Статус неизвестен: проверьте в MAX, ушло ли сообщение, прежде чем повторять."
COMMAND_NOT_DONE = "❌ Команда не выполнена: мост в MAX сейчас не работает. Повторите позже."
COMMAND_NOT_READY = "❌ Команда не выполнена: мост в MAX ещё запускается. Повторите через минуту."


def not_done(status, what="Не отправлено", otherwise=NOT_SENT) -> str:
    """The word to the person when the sidecar did not take a message or a command."""
    return f"❌ {what}: {FIX[status]}" if status in FIX else otherwise


def own_text(message) -> str:
    """The text (or the caption) of a Telegram message with the address of every hidden link after its words, as
    `expand_link_entities` of the Telegram adapter writes it (checked on Hermes 0.23.4 and 1.0.8)."""
    text = getattr(message, "text", None)
    entities = getattr(message, "entities", None)
    if not text:
        text, entities = getattr(message, "caption", None), getattr(message, "caption_entities", None)
    if not isinstance(text, str):
        return ""
    units = text.encode("utf-16-le")  # Telegram counts UTF-16 units
    found = []
    for entity in entities or ():
        url = getattr(entity, "url", None)
        if str(getattr(entity, "type", "")).split(".")[-1].lower() != "text_link" or not isinstance(url, str):
            continue
        start, end = 2 * entity.offset, 2 * (entity.offset + entity.length)
        if url.strip() and units[start:end].decode("utf-16-le").strip() != url.strip():
            found.append((len(units[:end].decode("utf-16-le")), f" ({url.strip()})"))
    for end, address in sorted(found, reverse=True):
        if not text.startswith(address, end):
            text = text[:end] + address + text[end:]
    return text


def _caption(event, caption: str) -> str:
    """The person's words for their photo or file: its caption, after the text they sent right before it, which
    the adapter puts in front. What else the adapter wrote there never goes to MAX: the text of a document (then
    the words alone are in `CAPTION_ATTR`), and the note that Hermes could not take the file, always the last
    paragraph and only when the event has no file."""
    words = event.__dict__.get(CAPTION_ATTR, getattr(event, "text", None)) or ""
    if not getattr(event, "media_urls", None):
        words = words.rpartition("\n\n")[0]
    return words if words.endswith(caption.strip()) else caption


def _number(value):
    from .bridge import number
    return number(value)


def _media_of(message) -> dict:
    """The kinds of media a Telegram message carries itself (one without a photo has `photo=()`, not None)."""
    return {kind: getattr(message, kind) for kind in MEDIA if getattr(message, kind, None)}


def _file(kind, value) -> dict:
    item = value[-1] if kind == "photo" and isinstance(value, (list, tuple)) and value else value
    return {"kind": kind, "file_id": getattr(item, "file_id", None), "size": getattr(item, "file_size", None)}


def _forward_line(origin):
    """("Переслано от …", from a bot): who a forwarded message is from, as Telegram tells it."""
    user = getattr(origin, "sender_user", None)
    if user is not None:
        name = " ".join(p for p in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if p)
        return (f"Переслано от {name}" if name else "Переслано"), getattr(user, "is_bot", False) is True
    chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    name = getattr(chat, "title", None) if chat is not None else getattr(origin, "sender_user_name", None)
    return (f"Переслано от {name}" if name else "Переслано"), False


def handle(event, bridge, *, data_dir, call, notify, sync, log, defer):
    """The hook's answer for a message of the bridge's direct chat (see the module docstring). Runs in a worker
    thread; what the sidecar has to be asked is given to `defer`, to be run after the answer."""
    source = getattr(event, "source", None)
    thread = _number(getattr(source, "thread_id", None))
    reply_to = _number(getattr(event, "reply_to_message_id", None))
    try:
        raw = getattr(event, "raw_message", None)
        quote = getattr(raw, "reply_to_message", None) if raw is not None else None
        quote_thread = _number(getattr(quote, "message_thread_id", None)) if quote is not None else None
        # the message itself settles what the event left out; when the two disagree, nothing is sent
        raw_thread = _number(getattr(raw, "message_thread_id", None)) if raw is not None else None
        if thread is None:
            thread = raw_thread
        elif raw_thread is not None and raw_thread != thread:
            log("bridge_dm", status="thread_mismatch")
            return SKIP
        if reply_to is None and quote is not None:
            reply_to = _number(getattr(quote, "message_id", None))
        try:
            found = links.dm_lookup(Path(data_dir) / BRIDGE_DB, bridge["chat_id"], thread, reply_to, quote_thread)
        except links.Unavailable as exc:
            log("bridge_dm", status="db_unavailable", why=str(exc))
            if thread is None and reply_to is None:
                return None
            if thread is not None:
                text = UNAVAILABLE
                if str(exc) in ("missing", "no_topics"):  # waiting does not help: a start of the sidecar makes them
                    text = NO_TOPICS if bridge["enabled"] else NO_TOPICS_OFF
                notify(bridge, _number(getattr(event, "message_id", None)), text, thread)
            return SKIP
        topic, quote_info, quote_chat = found["topic"], found["quote"], found.get("quote_topic_chat")
        message_id = _number(getattr(event, "message_id", None))
        if topic is None:
            if quote_info is None:
                return None
            log("bridge_dm", status="quoted_max")
            if thread is not None and message_id is not None:
                notify(bridge, message_id, QUOTED_MAX, thread)
            return SKIP

        def attempt(step):
            try:
                step()
            except Exception as exc:  # the person thinks it went: say it did not
                log("bridge_dm_error", error_type=type(exc).__name__)
                if message_id is not None:
                    notify(bridge, message_id, UNREADABLE, thread)
        attempt(lambda: _in_topic(event, raw, quote, quote_info, quote_chat, topic, thread, message_id, reply_to,
                                  bridge, data_dir=data_dir, call=call, notify=notify, sync=sync, log=log,
                                  defer=lambda step: defer(lambda: attempt(step))))
    except Exception as exc:  # fail closed: see the module docstring
        log("bridge_dm_error", error_type=type(exc).__name__)
        if thread is None and reply_to is None:
            return None
    return SKIP


def _in_topic(event, raw, quote, quote_info, quote_chat, topic, thread, message_id, reply_to, bridge, *, data_dir, call, notify,
              sync, log, defer):
    """A message in a bridge topic: to MAX, or a short answer why not. Its outcome is `skip` anyway."""
    def say(text):
        if message_id is not None:
            notify(bridge, message_id, text, thread)

    if not topic["current"]:
        log("bridge_dm", status="replaced_topic")
        return say(REPLACED)
    if quote_chat is not None and quote_chat != topic["max_chat_id"]:  # a quote from another bridge topic
        log("bridge_dm", status="other_chat_quote")
        return say(OTHER_CHAT)
    if raw is None:
        log("bridge_dm", status="no_raw_message")
        return say(UNREADABLE)
    own_media = _media_of(raw)
    own = own_text(raw)
    typed = getattr(event, TYPED_ATTR, None)
    event_text = str(getattr(event, "text", "") or "")
    if not own_media and not own.strip() and not event_text.strip():
        log("bridge_dm", status="empty")
        return None
    if not bridge["enabled"]:
        log("bridge_dm", status="disabled")
        return say(DISABLED)
    user_id = str(getattr(getattr(event, "source", None), "user_id", "") or "")
    if user_id not in bridge["moderator_ids"] or message_id is None:  # everyone allowed is a moderator too
        log("bridge_dm", status="not_allowed")
        return None

    if own_media:
        # quoted media put a cache note into the event text: then only the message's own caption
        text = own if quote is not None and _media_of(quote) else _caption(event, own)
        glued = False
    else:
        if isinstance(typed, str):
            text = typed
            glued = typed.strip() != own.strip()
        else:
            text = own
            if event_text.strip() != own.strip():
                log("bridge_dm", status="glued_unclear")
                return say(ONE_BY_ONE)
            glued = False
    lines = text.splitlines()
    if any(line.lstrip().startswith("!") for line in lines):
        return _command(text, quote_info, topic, thread, message_id, reply_to, bridge, user_id, data_dir=data_dir, call=call,
                        say=say, sync=sync, log=log, defer=defer)
    if user_id not in bridge["allowed_user_ids"]:  # a moderator: commands only, nothing to MAX
        log("bridge_dm", status="not_allowed")
        return None
    if any(line.lstrip().startswith("/") for line in lines):
        log("bridge_dm", status="slash")
        return say(SLASH)
    if any(kind in NOT_SENDABLE for kind in own_media):
        log("bridge_dm", status="not_sendable")
        return say(NOT_THIS)
    if own_media and (getattr(raw, "media_group_id", None)
                      or len(getattr(event, "media_urls", None) or ()) > 1 + bool(quote is not None and _media_of(quote))):
        log("bridge_dm", status="several_files")
        return say(ONE_BY_ONE)
    origin = getattr(raw, "forward_origin", None)
    if origin is not None:
        if glued:
            log("bridge_dm", status="forward_glued")
            return say(FORWARD_GLUED)
        line, from_bot = _forward_line(origin)
        if from_bot:
            log("bridge_dm", status="forward_from_bot")
            return say(COPY)
        text = f"{line}\n{text}" if text else line
    target = None
    if quote_info is not None and quote_info["kind"] == "message":
        if quote_info["max_chat_id"] != topic["max_chat_id"]:
            log("bridge_dm", status="other_chat_quote")
            return say(OTHER_CHAT)
        target = None if glued else _number(getattr(quote, "message_id", None))
    elif quote_info is not None and quote_info["kind"] == "thread" and quote_info["max_chat_id"] != topic["max_chat_id"]:
        log("bridge_dm", status="other_chat_quote")
        return say(OTHER_CHAT)
    file = None
    if own_media:
        kind = next(k for k in SENDABLE if k in own_media)
        file = _file(kind, own_media[kind])
    args = {"tg_chat_id": bridge["chat_id"], "thread_id": thread, "tg_message_id": message_id, "text": text,
            "reply_to": target, "file": file}

    def hand_over():
        answer = call(data_dir, "bridge_say", args, CALL_TIMEOUT)
        status = answer.get("status") if isinstance(answer, dict) else None
        log("bridge_say", status=status, file=None if file is None else file["kind"])
        if status in TAKEN:
            return
        if status == "bridge_not_ready" and sync is not None:
            sync.kick(force=True)
        say(NOT_READY if status == "bridge_not_ready" else UNKNOWN if status in ("sidecar_timeout", "sidecar_lost")
            else not_done(status))
    defer(hand_over)


def _command(text, quote_info, topic, thread, message_id, reply_to, bridge, user_id, *, data_dir, call, say, sync, log,
             defer):
    """`!…` in a bridge topic: a known command as a reply to a message of a person of this chat goes to
    the sidecar; anything else gets a hint. Nothing goes to MAX."""
    known = COMMANDS.get(text.strip().lower())
    if known is not None and known[0] == "delete":
        # her own message of this topic: neither a bridge post nor a post of the bot, known only by its topic;
        # the sidecar checks in its journal that it went to MAX from here. Only who may write to MAX may delete.
        ours = (quote_info is not None and quote_info["kind"] == "thread"
                and quote_info["max_chat_id"] == topic["max_chat_id"])
        allowed = bridge["allowed_user_ids"]
    else:
        ours = quote_info is not None and (
            (quote_info["kind"] == "message" and quote_info["max_chat_id"] == topic["max_chat_id"])
            or quote_info["kind"] == "post")
        allowed = bridge["moderator_ids"]
    if known is None or not ours or user_id not in allowed:
        log("bridge_command", status="hint")
        return say(HINT)
    command, block = known
    args = {"tg_chat_id": bridge["chat_id"], "thread_id": thread, "tg_message_id": message_id,
            "reply_to": reply_to, "command": command, "block": block}

    def hand_over():
        answer = call(data_dir, "bridge_command", args, CALL_TIMEOUT)
        status = answer.get("status") if isinstance(answer, dict) else None
        log("bridge_command", status=status, command=command)
        if status in COMMAND_TAKEN:
            return
        if command == "delete" and status in ("sidecar_timeout", "sidecar_lost"):  # it may be under way already
            return say(DELETE_UNKNOWN)
        if status == "bridge_not_ready" and sync is not None:
            sync.kick(force=True)
        say(COMMAND_NOT_READY if status == "bridge_not_ready"
            else not_done(status, "Команда не выполнена", COMMAND_NOT_DONE))
    defer(hand_over)
