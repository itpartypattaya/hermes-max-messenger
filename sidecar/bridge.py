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
  text version instead, which says where to listen: one file never stops the bridge. An upload with no
  answer in time may have landed: nothing more is posted for it, as with a photo;
- a voice message of `voice_summary.min_seconds` or more, once posted, gets two lines about it in its
  caption ("🤖 О чём" / "👉 Итог") from a short Hermes process (`voice_summary.py`), when the plugin
  turned that on; until then, or when it fails, the caption stays as it was;
- with `media` on (0.6.0; the plugin sends it only when the owner turned it on): a message with one photo
  or one file as a Telegram photo or document (under its own name, made safe), the same first line and
  its text as the caption. The file link is asked of MAX right before the upload, never when queued (a
  photo's link comes with the message and lives about a day; one that answers 403/404/410 is asked for
  once more: a file's link anew, a photo's message read again). A file MAX marks `unsafe` is never
  downloaded, nor one over `max_bytes`; those, a failed download, and an attachment Telegram does not
  take in any form (a photo it refuses goes as a document first) are posted as text saying what it was
  and to open it in MAX. Telegram not reached, 5xx or 429: the queue waits and the attachment goes later,
  downloaded once (one file waits in memory, MAX is not asked again). MAX not connected when a file's
  turn comes: it waits for MAX up to `MAX_WAIT`, then goes as text. An
  upload with no answer in time may have landed: nothing more is posted for it (no second post), the
  message counts as handled. Several photos or files in one message, videos and stickers stay marks;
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
first page of chats and, in each chat with something newer than its boundary (`links.read_to`), the last
`history` messages. That is bounded on purpose: what lies outside it is not looked for, so the posts follow a
note that messages may be missing. Nor is anything older than `KEEP_SECONDS`: what the bridge handled then is
forgotten. The boundary of a chat moves only once its history was read with nothing left to post, never with a
live message: that one may be newer than a missed one. A chat (or the list) MAX did not give, and the chat of a
live message that could not be prepared, are read again after a pause (`_miss`).

MAX away for longer than the quick attempts, or asking for a new sign-in: said once in Telegram, with the command
to run (`on_down`), in the topic of the group layout or in the topic of a direct chat that had the last message.

A reply in the topic (`reply`): the plugin's hook has checked who wrote it; here it is matched to
its MAX message through `links`, written to the send journal as `accepted` (keyed by the Telegram
message, so a second delivery sends nothing) and answered at once; it is sent afterwards, one at a
time, through `send.deliver`, the same path as agent sends, and literally: `*` or `#` of a person is not markup. The outcome goes on the person's reply:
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
import os
import time
import unicodedata
from collections import deque

from .contract import TelegramError
from .links import KEEP_SECONDS
from .media import fetch as fetch_file
from .media import ogg_seconds, photo_name
from .send import deliver
from .text import cut_utf16, utf16_len, visible
from .voice_summary import TIMEOUT as VOICE_TIMEOUT, Summaries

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
VOICE_ABOUT = "🤖 О чём: {}"
VOICE_ASK = "👉 Итог: {}"
CONTACT_LINE = "📇 Контакт: {name}"
NO_NUMBER = " (номер MAX не отдал)"
MEDIA_TIMEOUT = 90.0  # fetching (30 s) and uploading (60 s) one voice message
GAP_NOTE = ("MAX: мост какое-то время не работал. Ниже — сообщения, пришедшие за это время "
            "(до {history} последних в каждом недавнем чате). Могли быть пропуски — проверьте MAX.")
SUMMARY = ("MAX: ещё {count} сообщ. не уместились в ветку (здесь не больше {per_minute} в минуту), "
           "прочитайте их в MAX. От: {who}.")
NO_NAME = "без имени"
READ_AGAIN, READ_AGAIN_MAX = 30.0, 600.0  # pauses before asking MAX again for what it did not give
RECONNECT = "Подключиться сразу — команда в терминале на машине Hermes:\nhermes max-messenger reconnect"
SIGN_IN = ("Команды в терминале на машине Hermes, по очереди:\nhermes max-messenger stop\n"
           "hermes max-messenger logout\nhermes max-messenger login\nhermes max-messenger start")
DOWN = {  # said once in Telegram when the connection to MAX is gone for long, by its state
    "disconnected": "⚠️ MAX не отвечает, мост пока не работает. Он пробует подключиться каждые 10 минут; пропущенные "
                    f"сообщения придут, когда связь вернётся. {RECONNECT}",
    "auth_required": f"⚠️ MAX требует войти в аккаунт заново, без этого мост не заработает. {SIGN_IN}",
}
SEND_TIMEOUT = 8.0
SENDER_TIMEOUT = 1.0  # asking MAX whose old post it is, inside the hook's 2 s
SENT_REACTION = "👍"
EDITED_MARK = "✏️ изменено в MAX"   # right under the head line, so a cut text keeps it
DELETED_MARK = "🗑 Удалено в MAX"    # what a post says once its MAX message is deleted and the post cannot go
DELETE_POST_SECONDS = 48 * 3600     # Telegram lets a bot delete its post this long
CHANGE_WAIT = 10                    # the longest 429 an edit or a deletion waits out: answers wait behind it
DO_NOT_REPEAT = " Не отправляйте повторно — посмотрите чат в MAX."
ANSWERS = {
    "sent_verified": "✅ Отправлено в MAX.",  # when the reaction could not be set
    "sent_unverified": "⚠️ Ушло в MAX, но проверить не удалось." + DO_NOT_REPEAT,
    "unknown": "❓ Неизвестно, дошло ли сообщение до MAX." + DO_NOT_REPEAT,
    # a deletion a restart cut (0.8.0): never "not sent"
    "delete_unverified": "⚠️ Удаление этого сообщения прервал перезапуск моста — проверьте в приложении MAX, "
                         "не подтвердил ли он его. Повторить можно ещё одним «!удалить».",
}
NOT_SENT = {  # failed_before_send, by reason
    "max_refused": "❌ Не отправлено: MAX не принял сообщение.",
    "not_text": "❌ Не отправлено: через мост в MAX уходит только текст.",
    "max_unavailable": "❌ Не отправлено: MAX сейчас не подключён. Ответьте ещё раз позже.",
    "restart": "❌ Не отправлено: мост перезапускался. Ответьте ещё раз.",
    "command": "❌ Не отправлено: сообщения, которые начинаются с «!», в MAX не уходят — это команды моста.",
    "too_big": "❌ Не отправлено: файл больше 20 МБ — отправьте его из MAX.",
    "file_failed": "❌ Не отправлено: файл не дошёл до MAX. Отправьте ещё раз или из самого MAX.",
    "other_chat": "❌ Не отправлено: это цитата из переписки с другим человеком.",
    "empty": "❌ Не отправлено: пустое сообщение.",
}
AWAY = {  # `max_unavailable` when waiting alone does not help, or takes long, by the state of the connection
    "disconnected": f"MAX не отвечает. Мост пробует подключиться каждые 10 минут, повторите после этого. {RECONNECT}",
    "auth_required": f"MAX требует войти в аккаунт заново, само это не пройдёт. {SIGN_IN}\nПосле этого повторите.",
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
    # `!удалить` (0.8.0)
    "deleted": "🗑 Удалено в MAX у всех.",
    "delete_unverified": "⚠️ MAX не подтвердил удаление — проверьте в приложении. Повторить можно ещё одним "
                         "«!удалить».",
    "already_deleted": "🗑 Этого сообщения в MAX уже нет.",
    "not_own_message": "❓ «!удалить» — ответом на ваше собственное сообщение, которое ушло отсюда в MAX. "
                       "Ничего не удалено.",
    "not_sent": "❓ Это сообщение не ушло в MAX или его исход неизвестен — удалять нечего. Проверьте в MAX.",
    "still_sending": "⏳ Это сообщение ещё отправляется — дождитесь итога и повторите «!удалить».",
    "not_verified": "❓ Отправка этого сообщения не подтвердилась — мост его не удаляет. Удалите в приложении MAX.",
    "delete_not_found": "❓ MAX не нашёл это сообщение — ничего не удалено. Проверьте в приложении MAX.",
    "too_old": "❌ Сообщение старше 48 часов — мост его не удаляет. Удалите его в приложении MAX.",
    "delete_not_done": "❌ Не удалено: MAX сейчас не отвечает. Повторите позже.",
    "delete_busy": "⏳ Это сообщение уже удаляется.",
}
COMMANDS = {"hide", "unhide", "delete"}
DELETABLE = {"sent_verified", "delete_unverified"}  # only a send read back the same: its id is surely hers
SENDING = {"accepted", "started", "sent"}
DELETE_WINDOW_MS = 48 * 3600 * 1000  # "for everyone" in MAX: how long it works is not confirmed live
REPLY_FIELDS = ("tg_chat_id", "tg_message_id", "reply_to")
# the bridge in a direct chat with the bot (0.5.0): one topic per MAX chat
TOPIC_NAME = 128  # Telegram's limit for a topic name
NO_TITLE = "без названия"
INTRO = ("Переписка с {name} в MAX. Всё, что вы напишете здесь, уйдёт этому человеку в MAX. С ассистентом — "
         "в других темах. Команды ответом на сообщение человека: !скрыть, !вернуть; на своё: !удалить.")
INTRO_GROUP = ("Переписка группы «{name}» в MAX. Всё, что вы напишете здесь, уйдёт в эту группу в MAX. "
               "С ассистентом — в других темах. Команды ответом на сообщение человека: !скрыть, !вернуть; "
               "на своё: !удалить.")
GROUP_MARK = "👥 "
HISTORY_NOTE = "Показаны последние {history} сообщ. этого чата, более ранние — в MAX."
SEED_DAYS = 14
SEED_PAGES = 10
DEFER_SECONDS = 600.0
CREATE_STREAK = 3          # chats in a row whose topic cannot be made: the bridge stops
FILE_LIMIT = 20 * 1024 * 1024  # what a bot may fetch from Telegram
FILE_KINDS = {"photo", "document", "video", "voice", "audio"}
SAY_FIELDS = ("tg_chat_id", "thread_id", "tg_message_id")
# photos and files from MAX as attachments (0.6.0)
MEDIA_KINDS = {"PHOTO": "photo", "FILE": "document"}
MEDIA_MAX = 50 * 1024 * 1024   # what a bot may upload
PHOTO_LIMIT = 10 * 1024 * 1024  # what Telegram takes as a photo; a bigger one goes as a document
FETCH_TIMEOUT = 60.0           # fetching one photo or file from MAX
UPLOAD_TIMEOUT = 130.0         # the client's own limit for an upload (120 s) and a margin
EXPIRED = {403, 404, 410}      # a link that may have run out: asked for once more
MAX_WAIT = 600.0               # a file whose link needs MAX waits this long for MAX to come back
NAME_LIMIT = 128
PHOTO_AS_TEXT = {"failed": "[фото — сюда не загрузилось, смотрите в MAX]",
                 "too_big": "[фото больше {limit} — смотрите в MAX]"}
FILE_AS_TEXT = {"failed": "[файл «{name}»{size} — сюда не загрузился, откройте в MAX]",
                "too_big": "[файл «{name}»{size} — больше {limit}, откройте в MAX]",
                "unsafe": "[⚠️ файл «{name}»{size} — MAX считает его опасным, сюда не загружен. Откройте в MAX, "
                          "только если доверяете отправителю]"}
UNKNOWN = object()          # an upload with no answer in time: the post may be there, nothing more goes
NO_CARD = object()          # a topic without a card: a group
GONE = object()            # Telegram refused a post to a topic, or making a topic (400/404)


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


def _size(n) -> str:
    if n < 1024 * 1024:
        return f"{max(1, round(n / 1024))} КБ"
    mb = n / (1024 * 1024)
    return (f"{mb:.1f}".replace(".", ",") if mb < 10 else str(round(mb))) + " МБ"


def _file_name(name) -> str:
    """A file name of another person for Telegram: no path and no control, format (a bidi override could
    show `…fdp.exe` as a PDF) or line separator characters; at most `NAME_LIMIT`, its extension kept."""
    clean = "".join(c for c in name if c not in "/\\" and unicodedata.category(c)[0] != "C"
                    and unicodedata.category(c) not in ("Zl", "Zp")).strip() if isinstance(name, str) else ""
    if len(clean) > NAME_LIMIT:
        root, ext = os.path.splitext(clean)
        ext = ext[:16]
        clean = root[:NAME_LIMIT - len(ext)] + ext
    return clean or "file"


def _attaches(message) -> list:
    """The attachments of a message and of the message it forwards."""
    out = list(message.get("attaches") or [])
    link = message.get("link") or {}
    if _code(link.get("type")) == "FORWARD" and isinstance(link.get("message"), dict):
        out += link["message"].get("attaches") or []
    return out


def _media(value):
    """The media settings as the plugin sends them: None (off), a valid dict, or False (invalid)."""
    if value is None:
        return None
    size = value.get("max_bytes") if isinstance(value, dict) else None
    return {"max_bytes": size} if _int(size) and 0 < size <= MEDIA_MAX else False


def _voice_summary(value):
    """The summary settings as the plugin sends them: None (off), a valid dict, or False (invalid)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return False
    minimum, hermes, home = value.get("min_seconds"), value.get("hermes"), value.get("hermes_home")
    if not (_int(minimum) and minimum > 0) or not all(isinstance(p, str) and p.strip() for p in (hermes, home)):
        return False
    return {"min_seconds": minimum, "hermes": hermes, "hermes_home": home}


def _parse(args, layout="topic"):
    """(settings without the token, token), or None when anything is off. `topic`: a group chat (a
    negative id) and its topic; `dm` (0.5.0): a direct chat with the bot (a positive id), no topic."""
    if not isinstance(args, dict) or type(args.get("enabled")) is not bool:
        return None
    if not args["enabled"]:
        return {"enabled": False}, None
    chat_id, thread_id = args.get("chat_id"), args.get("thread_id")
    if not _int(chat_id) or (layout == "dm") != (chat_id > 0) or (layout == "dm" and thread_id is not None):
        return None
    groups, token = args.get("group_ids", []), args.get("token")
    contact_phone = args.get("contact_phone", False)
    if not _int(chat_id) or (thread_id is not None and not _int(thread_id)):
        return None
    if not isinstance(groups, list) or not all(_int(g) for g in groups) or type(contact_phone) is not bool:
        return None
    if not isinstance(token, str) or not 0 < len(token) <= 256 or any(c.isspace() for c in token):
        return None
    voice_summary, media = _voice_summary(args.get("voice_summary")), _media(args.get("media"))
    if voice_summary is False or media is False:
        return None
    return {"enabled": True, "layout": layout, "chat_id": chat_id, "thread_id": thread_id,
            "group_ids": sorted(set(groups)), "contact_phone": contact_phone, "voice_summary": voice_summary,
            "media": media}, token


def _delete_ids(rec) -> dict:
    """The ids of a bridge reply, kept in every record of its deletion."""
    return {k: rec[k] for k in ("source", "chat_id", "max_message_id", "tg_chat_id", "tg_message_id", "thread_id")
            if k in rec}


class Bridge:
    def __init__(self, conn, links, *, telegram_factory, journal=None, notices=(), clock=time.time,
                 sleep=asyncio.sleep, per_minute=PER_MINUTE, history=HISTORY, timeout=15.0, fetch_media=fetch_file,
                 voice_dir=None, spawn_voice=None, voice_timeout=VOICE_TIMEOUT, voice_out=None):
        self._conn = conn
        self._voice_out = voice_out  # a voice of a topic re-encoded for MAX (0.8.0), or None: as it came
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
        # the direct-chat layout: chats waiting for their topic (until when), chats whose topic was made
        # again in this process, chats to make a new topic for, chats in a row whose topic failed,
        # topic names given (name → MAX chat)
        self._deferred, self._remade, self._renew = {}, set(), set()
        self._failed_creates, self._given, self._given_loaded = [], {}, False
        self._seed_listed = False  # `_seed` read the whole chat list: only then the last topic means `seeded`
        self._wake = asyncio.Event()  # set when something is queued: a pump waiting for a chat goes on
        self._missed, self._again = set(), None  # chats to read again (None among them: the list), and the task
        self._closed = False
        self._held = None  # (queue item, bytes): a downloaded file whose upload waits for Telegram
        # 0.10.0: the queue item being posted right now, and what MAX changed about it meanwhile: deleted
        # (keys) or edited (key → the message as edited), applied once its post is there
        self._sending, self._doomed, self._late_edits = None, set(), {}
        # keys of messages not queued yet (MAX is asked for the chat and the name): a change is kept the same way
        self._preparing = set()
        self._summaries = None if voice_dir is None else Summaries(
            voice_dir, done=self._summary_done, spawn=spawn_voice, timeout=voice_timeout)

    # -- settings --------------------------------------------------------------------------
    def _on(self) -> bool:
        return bool(self._settings and self._settings["enabled"] and self._client is not None)

    def _dm(self) -> bool:
        return bool(self._settings and self._settings.get("layout") == "dm")

    def state(self) -> dict:
        return {"enabled": bool(self._settings and self._settings["enabled"]),
                "layout": self._settings.get("layout") if self._settings else None,
                "token": "set" if self._token else "missing", "telegram": self._telegram,
                "queued": len(self._queue), "hidden": self.links.hidden_count(),
                "deferred": len(self._deferred)}

    async def configure(self, args):
        """`bridge_configure`: a group chat (negative id) and its topic."""
        return await self._configure(args, "topic")

    async def configure_dm(self, args):
        """`bridge_configure_dm` (0.5.0): a direct chat with the bot (positive id), one topic per MAX chat.
        A sidecar of 0.4 does not know this operation, so it never posts into a direct chat."""
        return await self._configure(args, "dm")

    async def _configure(self, args, layout):
        parsed = _parse(args, layout)
        if parsed is None:
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "Bridge settings: enabled (bool); when on, an integer chat_id (negative: a group "
                            "with thread_id, integer or null; positive, through bridge_configure_dm: a direct "
                            "chat, no thread_id), group_ids (integers), contact_phone (bool, optional), "
                            "voice_summary (min_seconds, hermes, hermes_home; optional), media (max_bytes, "
                            "1 to 50 MB; optional) and the bot token."}
        settings, token = parsed
        was_on = self._on()
        old = self._settings or {}
        if self._summaries is not None and (not settings.get("voice_summary")
                                            or old.get("chat_id") != settings.get("chat_id")):
            self._summaries.clear()  # what waits would land in a chat it was not meant for, or unasked
        if not settings["enabled"]:
            self._settings = settings
            self.links.put("enabled", "0")
            self._queue.clear()
            self._queued.clear()
            self._held = None
            await self._drop_client()
            return {"ok": True, "status": "ok", "bridge": self.state()}
        target = (f"dm:{settings['chat_id']}" if layout == "dm"
                  else f"{settings['chat_id']}:{settings['thread_id']}")
        if self.links.get("enabled") != "1" or self.links.get("target") != target:
            self.links.put("enabled_at", str(int(self._clock() * 1000)))
            self.links.put("target", target)
            self.links.put("enabled", "1")
            logger.info("bridge: turned on for a topic")
        if old.get("chat_id") != settings["chat_id"]:  # what waits or is being posted was meant for the old chat
            if self._task is not None and not self._task.done():
                self._task.cancel()
                await asyncio.wait({self._task})
            self._queue.clear()
            self._queued.clear()
            self._held = None
            self._replies = deque(job for job in self._replies if "say" not in job)  # answers name people
        changed = settings != self._settings or token != self._token
        self._settings = settings
        if token != self._token:
            await self._drop_client()
            self._token, self._client = token, self._factory(token)
        if changed and self._telegram == "refused":
            self._telegram, self._failures = "ok", 0
            logger.info("bridge: new settings, posting again")
        await self._seed()
        if layout == "dm" and not any(it.get("kind") == "seed" for it in self._queue):
            for chat_id in self.links.without_card(settings["chat_id"]):  # topics opened before cards (0.5.0)
                self._push({"kind": "seed", "chat": chat_id, "key": None, "time": None, "who": None,
                            "sender": None, "voice": None, "text": None})
        if not was_on:
            await self._catch_up()
        self._kick()
        if self._notices:
            self._replies.extend({"report": r} for r in self._notices)
            self._notices = []
            self._kick_replies()
        await self.on_down()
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
                and not types & SERVICE and _code(message.get("status")) != "REMOVED")

    def _since(self) -> int:
        return int(self.links.get("enabled_at") or 0)

    def _boundary(self, chat_id) -> int:
        """Every message of the chat up to this MAX time is handled, or not the bridge's to post."""
        return max(self._since(), self.links.read_to(chat_id), int((self._clock() - KEEP_SECONDS) * 1000))

    def _leave_out(self, chat_id, message) -> bool:
        """A message of a hidden sender, or from before they were shown again: marked handled (so no catch-up
        brings it back), not posted."""
        if not self.links.left_out(message["sender"], message["time"]):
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

    async def _item(self, adapter, message, chat, edited=False) -> dict:
        who = await self._who(adapter, message["sender"])
        if _code(chat.get("type")) == "DIALOG":
            head = f"👤 {who} · личный"
        else:
            head = f"👥 {who} · группа «{visible(chat.get('title') or 'без названия')}»"
        if edited:
            head += "\n" + EDITED_MARK
        body, attaches = message.get("text") or "", _attaches(message)
        link = message.get("link") or {}
        if _code(link.get("type")) == "FORWARD" and isinstance(link.get("message"), dict):
            body = "[пересланное] " + (link["message"].get("text") or "")
        voice = next((a for a in attaches if _code(a.get("type")) == "AUDIO" and isinstance(a.get("url"), str)), None)
        media = None
        found = [a for a in attaches if _code(a.get("type")) in MEDIA_KINDS]
        if voice is None and self._settings.get("media") and len(found) == 1:  # several: an album, marks
            one = found[0]
            if (isinstance(one.get("base_url"), str) if _code(one.get("type")) == "PHOTO"
                    else _int(one.get("file_id"))):
                media = one
        contacts = [self._contact(a) for a in attaches if _code(a.get("type")) == "CONTACT"]
        marks = " ".join(MARKS.get(_code(a.get("type")), "[вложение]") for a in attaches
                         if a is not voice and a is not media and _code(a.get("type")) not in NOT_SHOWN | {"CONTACT"})
        item = {"key": (chat["id"], message["id"]), "chat": chat["id"], "time": message["time"], "who": who,
                "sender": message["sender"], "voice": None}
        if media is not None:
            lines = [head, body, *contacts, marks]
            item["media"] = {"kind": MEDIA_KINDS[_code(media.get("type"))], "ids": item["key"], "lines": lines,
                             "caption": _fit(lines, LIMIT_CAPTION)}
            if item["media"]["kind"] == "photo":
                item["media"].update(url=media["base_url"], photo_id=media.get("photo_id"))
            else:
                item["media"].update(file_id=media["file_id"], size=media.get("size"), name=media.get("name"),
                                     filename=_file_name(media.get("name")))
            # what goes if media is turned off before its turn: the marks, as without media
            plain = " ".join(p for p in (marks, MARKS[_code(media.get("type"))]) if p)
            item["text"] = _fit([head, body, *contacts, plain], LIMIT_UTF16)
            return item
        if voice is None:
            item["text"] = _fit([head, body, *contacts, marks], LIMIT_UTF16)
            return item
        duration = voice.get("duration")
        seconds = _seconds(duration)
        length = _length(seconds)
        as_text = VOICE_AS_TEXT.format(length=length).replace("  ", " ")  # no length: no double space
        item["text"] = _fit([head, body, *contacts, marks, as_text], LIMIT_UTF16)
        # the parts, uncut: a summary goes under the voice line and the caption is cut again after it
        parts = (head, VOICE_LINE.format(length=length).rstrip(), [body, *contacts, marks])
        item["voice"] = {"url": voice["url"], "seconds": seconds, "parts": parts,
                         "ms": duration if _int(duration) and duration >= 0 else None,
                         "caption": _fit([parts[0], parts[1], *parts[2]], LIMIT_CAPTION)}
        return item

    def _push(self, item):
        kind = item.get("kind")
        if kind is None and item["key"] is None and any(it["key"] is None and it.get("kind") is None
                                                        for it in self._queue):
            return  # one gap note is enough
        if kind == "seed" and any(it.get("kind") == "seed" and it["chat"] == item["chat"] for it in self._queue):
            return
        if item["key"] is not None:
            if item["key"] in self._queued or self.links.seen(*item["key"]):
                return
            self._queued.add(item["key"])
        self._queue.append(item)
        self._wake.set()

    async def on_message(self, message):
        """A live message from the adapter (`model_dump()` with `chat_id`)."""
        chat_id = None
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
            self._preparing.add((chat_id, message_id))
            try:
                chat = await self._chat(adapter, chat_id)
                if chat is None:  # MAX refused to give it now
                    return self._miss({chat_id})
                if not self._allowed(chat) or self._leave_out(chat_id, message):
                    return
                self._push(await self._item(adapter, message, chat))
            finally:
                self._preparing.discard((chat_id, message_id))
            self._kick()
        except Exception as exc:  # its chat is read again
            logger.warning("bridge: an incoming message was not queued (%s)", type(exc).__name__)
            if _int(chat_id):
                self._miss({chat_id})

    async def on_ready(self):
        """A new MAX connection: open the topics the settings could not (they came before it), post what came
        while there was none."""
        self.links.put("outage", "")
        if self._on():
            await self._seed()
            await self._catch_up()
            self._kick()

    async def on_down(self):
        """The connection to MAX is gone for long, or needs a person: say so once (`_say_down`). Also asked with
        every hand-over of the settings: the bridge may have had no token when it happened."""
        state = self._conn.status()["state"]
        if state in DOWN and self._on() and self.links.get("outage") != state:
            self._replies.append({"down": state})
            self._kick_replies()

    async def _say_down(self, state):
        if not self._on() or self._conn.status()["state"] != state or self.links.get("outage") == state:
            return
        chat_id, thread = self._settings["chat_id"], self._settings["thread_id"]
        if self._dm():  # never outside a topic: there the chat is the person's own with the assistant
            thread = self.links.latest_topic(chat_id)
            if thread is None:
                logger.warning("bridge: MAX is away (%s), and there is no topic to say it in", state)
                return
        message_id = await asyncio.wait_for(self._client.send_message(chat_id, DOWN[state], thread_id=thread),
                                            timeout=self._timeout)
        self.links.post(chat_id, message_id)
        self.links.put("outage", state)

    def _miss(self, chats=None):
        """MAX did not give these chats (None: the list of chats) now: read them again after a pause."""
        self._missed |= {None} if chats is None else chats
        if self._again is None or self._again.done():
            self._again = asyncio.get_running_loop().create_task(self._read_again())

    async def _read_again(self):
        pause = READ_AGAIN
        while self._missed and not self._closed:
            await self._sleep(pause)
            pause = min(pause * 2, READ_AGAIN_MAX)
            missed, self._missed = self._missed, set()
            if not self._on() or self._conn.adapter is None:
                return  # the next settings or connection read every chat anyway
            await self._catch_up(None if None in missed else missed)
            self._kick()

    async def _catch_up(self, only=None):
        """Queue what the bridge has not handled yet, of all chats or of `only` some (see the module docstring)."""
        adapter = self._conn.adapter
        if not self._on() or adapter is None:
            return
        me = adapter.me().get("id")
        try:
            chats = await asyncio.wait_for(adapter.fetch_chats(), timeout=self._timeout)
        except Exception as exc:
            logger.warning("bridge: catching up failed to list chats (%s)", type(exc).__name__)
            return self._miss(only)
        found, capped = [], set()
        for chat in chats:
            if not self._on():  # turned off meanwhile
                return
            if not _int(chat.get("id")) or not self._allowed(chat) or (only is not None and chat["id"] not in only):
                continue
            boundary = self._boundary(chat["id"])
            if (chat.get("last_event_time") or 0) <= boundary:
                continue
            try:
                raw = await asyncio.wait_for(adapter.fetch_history(chat["id"], backward=self._history),
                                             timeout=self._timeout)
            except Exception as exc:
                logger.warning("bridge: catching up failed to read a chat (%s)", type(exc).__name__)
                self._miss({chat["id"]})
                continue
            self._chats.setdefault(chat["id"], chat)
            raw = [{**m, "chat_id": chat["id"]} for m in raw if _int(m.get("id")) and _int(m.get("time"))]
            new = [m for m in raw if self._from_person(m, me) and m["time"] > boundary
                   and not self.links.seen(chat["id"], m["id"]) and not self._leave_out(chat["id"], m)]
            if not new:
                if raw:
                    self.links.set_read_to(chat["id"], max(m["time"] for m in raw))
                continue
            first = min(m["time"] for m in new)
            if (len(raw) >= self._history and min(m["time"] for m in raw) > boundary
                    and not any(m["time"] < first and self.links.seen(chat["id"], m["id"]) for m in raw)):
                capped.add(chat["id"])  # the chat may hold more than the bridge reads
            for m in new:
                if (chat["id"], m["id"]) not in self._queued:
                    found.append((m, chat))
                    self._preparing.add((chat["id"], m["id"]))
        if not found:
            return
        found.sort(key=lambda pair: pair[0]["time"])
        noted = self._dm()  # the direct chat gets no note outside a topic
        for m, chat in found:
            try:
                item = await self._item(adapter, m, chat)
            except Exception as exc:  # one message the bridge cannot make a post of does not hold up the others
                logger.warning("bridge: catching up failed on a message (%s)", type(exc).__name__)
                self._miss({chat["id"]})
                self._preparing.discard((chat["id"], m["id"]))
                continue
            if not noted:
                noted = True
                self._push({"key": None, "time": None, "text": GAP_NOTE.format(history=self._history), "who": None,
                            "sender": None, "voice": None})
            if self._dm() and chat["id"] in capped:
                capped.discard(chat["id"])
                self._push({"kind": "note", "chat": chat["id"], "key": None, "time": None, "who": None,
                            "sender": None, "voice": None, "text": HISTORY_NOTE.format(history=self._history)})
            self._push(item)
            self._preparing.discard((chat["id"], m["id"]))
        logger.info("bridge: catching up %d messages from %d chats", len(found), len({c["id"] for _, c in found}))

    def _drop_hidden(self):
        """Take messages of hidden senders out of the queue (marked handled); a gap note left alone goes too.
        Run by the pump when such a message comes up, and before a summary: a command only marks the sender."""
        keep = deque()
        for it in self._queue:
            if it["sender"] is not None and self.links.left_out(it["sender"], it["time"]):
                self._queued.discard(it["key"])
                self.links.mark(*it["key"], it["time"], sender_id=it["sender"])
            else:
                keep.append(it)
        if all(it["key"] is None and it.get("kind") is None for it in keep):
            keep.clear()  # a gap note left alone
        self._queue = keep

    # -- posting ---------------------------------------------------------------------------
    def _kick(self):
        self._wake.set()
        if self._queue and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._pump())

    async def idle(self):
        """Wait until the queues are done, or posting stopped (refused, no client)."""
        while True:
            summaries = self._summaries.task if self._summaries is not None else None
            running = [t for t in (self._task, self._reply_task, summaries) if t is not None and not t.done()]
            if not running:
                return
            await asyncio.wait({running[0]})
            if not running[0].cancelled():  # new settings for another chat stop the pump: that is "stopped" too
                running[0].result()

    def _took(self):
        self._telegram, self._failures = "ok", 0
        self._posted.append(self._clock())

    async def _post(self, text, thread_id):
        """One attempt; the Telegram message id, or None after the pause the failure calls for. In the
        direct chat a 400/404 is about the topic (deleted or closed): `GONE`, the bridge goes on."""
        s = self._settings
        try:
            message_id = await asyncio.wait_for(
                self._client.send_message(s["chat_id"], text, thread_id=thread_id), timeout=self._timeout)
        except TelegramError as exc:
            if exc.status == 429:
                logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                return None
            if exc.status in (400, 404) and self._dm():
                logger.warning("bridge: telegram refused a post to a topic (%s)", exc.status)
                return GONE
            if exc.status in REFUSED:
                self._telegram = "refused"
                logger.warning("bridge: telegram refused the post (%s); waiting for new settings", exc.status)
                return None
            return await self._backoff(exc.status)
        except Exception as exc:  # a timeout, or the client failed in a way it should not
            return await self._backoff(type(exc).__name__)
        self._took()
        return message_id

    async def _post_voice(self, item, thread_id):
        """The voice message, or its text version when anything about the file goes wrong."""
        voice, s = item["voice"], self._settings
        try:
            data, why = await asyncio.wait_for(self._fetch(voice["url"]), timeout=MEDIA_TIMEOUT), None
        except Exception as exc:
            data, why = None, _why(exc)
        if self.links.left_out(item["sender"], item["time"]):  # `!скрыть` came during the download: the pump drops it
            return None
        if data is None:
            logger.warning("bridge: a voice message went as text, not fetched (%s)", why)
            return await self._post(item["text"], thread_id)
        try:
            message_id = await asyncio.wait_for(
                self._client.send_voice(s["chat_id"], data, voice["caption"], thread_id=thread_id,
                                        duration=voice["seconds"]), timeout=MEDIA_TIMEOUT)
        except TelegramError as exc:
            if exc.status == 429:
                logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                return None
            if exc.timed_out:
                logger.warning("bridge: a voice upload got no answer in time; not posted again")
                return UNKNOWN
            logger.warning("bridge: a voice message went as text, not taken (%s)", exc.status)
            return await self._post(item["text"], thread_id)
        except asyncio.TimeoutError:
            logger.warning("bridge: a voice upload got no answer in time; not posted again")
            return UNKNOWN
        except Exception as exc:
            logger.warning("bridge: a voice message went as text, not taken (%s)", type(exc).__name__)
            return await self._post(item["text"], thread_id)
        self._took()
        item["posted_as"] = "voice"
        wanted = s.get("voice_summary")
        if (self._summaries is not None and wanted and voice["ms"] is not None
                and voice["ms"] >= wanted["min_seconds"] * 1000):
            job = {"key": item["key"], "chat_id": s["chat_id"], "message_id": message_id, "parts": voice["parts"]}
            if not self._summaries.add(job, data, wanted["hermes"], wanted["hermes_home"]):
                logger.warning("bridge: no voice summary, too many wait")
        return message_id

    def _media_text(self, item, why) -> str:
        """The text version of a photo or file post: what it was, why it is not here, where to open it."""
        media, limit = item["media"], _size((self._settings.get("media") or {}).get("max_bytes") or MEDIA_MAX)
        if media["kind"] == "photo":
            mark = PHOTO_AS_TEXT[why].format(limit=limit)
        else:
            name = cut_utf16(visible(media["name"]), 80) if isinstance(media["name"], str) and media["name"] else NO_NAME
            size = f", {_size(media['size'])}" if _int(media["size"]) and media["size"] >= 0 else ""
            mark = FILE_AS_TEXT[why].format(name=name, size=size, limit=limit)
        return _fit([*media["lines"], mark], LIMIT_UTF16)

    async def _post_media(self, item, thread_id):
        """The photo or file itself, else its text version (unsafe, too big, not fetched, or not taken by
        Telegram as a photo nor as a document). Telegram not reached or 5xx: None, the queue waits. An
        upload with no answer in time: `UNKNOWN`, nothing more is posted for it."""
        media, s = item["media"], self._settings
        held, self._held = self._held, None
        if held is not None and held[0] is item:  # downloaded before Telegram asked to wait
            data, why = held[1], None
        else:
            if media["kind"] == "document" and self._conn.adapter is None:  # its link needs MAX
                waited = self._clock() - item.setdefault("max_away_since", self._clock())
                if waited < MAX_WAIT:
                    logger.info("bridge: a file waits for MAX to come back")
                    await self._nap(min(MAX_WAIT - waited, 30))
                    return None
            data, why = await self._media_data(media, s["media"]["max_bytes"])
            if self.links.left_out(item["sender"], item["time"]):  # as in `_post_voice`
                return None
        if data is None:
            logger.warning("bridge: a %s went as text (%s)", media["kind"], why)
            return await self._post(self._media_text(item, why), thread_id)
        ways = ("photo", "document") if media["kind"] == "photo" and len(data) <= PHOTO_LIMIT else ("document",)
        for way in ways:
            try:
                if way == "photo":
                    call = self._client.send_photo(s["chat_id"], data, media["caption"], thread_id=thread_id)
                else:
                    call = self._client.send_document(s["chat_id"], data, media.get("filename") or photo_name(data),
                                                      media["caption"], thread_id=thread_id)
                message_id = await asyncio.wait_for(call, timeout=UPLOAD_TIMEOUT)
            except TelegramError as exc:
                if exc.status == 429:
                    logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                    self._held = (item, data)
                    await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                    return None
                if exc.timed_out:
                    logger.warning("bridge: a %s upload got no answer in time; not posted again", way)
                    return UNKNOWN
                if exc.status is None or exc.status >= 500:
                    self._held = (item, data)
                    return await self._backoff(exc.status)
                logger.warning("bridge: telegram did not take a %s (%s)", way, exc.status)
                continue
            except asyncio.TimeoutError:
                logger.warning("bridge: a %s upload got no answer in time; not posted again", way)
                return UNKNOWN
            except Exception as exc:  # the client failed in a way it should not
                self._held = (item, data)
                return await self._backoff(type(exc).__name__)
            self._took()
            item["posted_as"] = "media"
            return message_id
        return await self._post(self._media_text(item, "failed"), thread_id)

    async def _media_data(self, media, limit):
        """(the bytes, None) or (None, why: `unsafe`, `too_big`, `failed`)."""
        if media["kind"] == "document" and _int(media["size"]) and media["size"] > limit:
            return None, "too_big"
        url = media.get("url")
        for attempt in (1, 2):
            if media["kind"] == "document":
                link = await self._file_link(media)
                if link is None:
                    return None, "failed"
                if link["unsafe"] is not False:
                    return None, "unsafe"
                url = link["url"]
            elif attempt == 2:
                url = await self._photo_again(media)
                if url is None:
                    return None, "failed"
            try:
                data = await asyncio.wait_for(self._fetch(url, limit=limit, timeout=FETCH_TIMEOUT),
                                              timeout=FETCH_TIMEOUT + 5)
                return data, None
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code == "too_big":
                    return None, "too_big"
                if code in EXPIRED and attempt == 1:
                    logger.info("bridge: a %s link answered %s; asking MAX again", media["kind"], code)
                    continue
                logger.warning("bridge: a %s was not fetched (%s)", media["kind"], _why(exc))
                return None, "failed"
        return None, "failed"

    async def _file_link(self, media):
        """`{"url", "unsafe"}` of a file, asked of MAX now, or None."""
        adapter = self._conn.adapter
        if adapter is None:
            return None
        try:
            link = await asyncio.wait_for(adapter.file_url(*media["ids"], media["file_id"]), timeout=self._timeout)
        except Exception as exc:  # the text of a PyMax error may hold ids: only its type
            logger.warning("bridge: MAX gave no file link (%s)", type(exc).__name__)
            return None
        return link if isinstance(link, dict) and isinstance(link.get("url"), str) else None

    async def _photo_again(self, media):
        """A new link of a photo: its message read again from MAX; None when MAX does not give it."""
        adapter = self._conn.adapter
        if adapter is None:
            return None
        try:
            message = await asyncio.wait_for(adapter.get_message(*media["ids"]), timeout=self._timeout)
        except Exception as exc:
            logger.warning("bridge: a message was not read again (%s)", type(exc).__name__)
            return None
        return next((a["base_url"] for a in _attaches(message or {}) if _code(a.get("type")) == "PHOTO"
                     and a.get("photo_id") == media["photo_id"] and isinstance(a.get("base_url"), str)), None)

    async def _send(self, item, thread_id):
        if item.get("media") and self._settings.get("media"):  # turned off meanwhile: the text with marks
            return await self._post_media(item, thread_id)
        if item["voice"]:
            return await self._post_voice(item, thread_id)
        return await self._post(item["text"], thread_id)

    def _handled(self, item, message_id):
        """The item left the queue: a MAX message is marked (with its post and how it went, when known), another
        post kept. What MAX changed while it was being posted is applied now that the post is there."""
        self._remove(item)
        tg, known = self._settings["chat_id"], message_id is not UNKNOWN
        key = item["key"]
        if key is not None:
            self._queued.discard(key)
            self.links.mark(*key, item["time"], tg_chat_id=tg if known else None,
                            tg_message_id=message_id if known else None, sender_id=item["sender"],
                            post_kind=item.get("posted_as", "text") if known else None)
            if key in self._doomed:
                self._doomed.discard(key)
                self._late_edits.pop(key, None)
                self.on_change({"kind": "delete", "chat_id": key[0], "message_ids": [key[1]], "ttl": False})
            elif key in self._late_edits:
                self.on_change({"kind": "edit", "message": self._late_edits.pop(key)})
        elif known:
            self.links.post(tg, message_id)

    def _drop(self, item):
        """A queued message deleted in MAX: out of the queue, marked handled, never posted."""
        self._remove(item)
        self._queued.discard(item["key"])
        self._doomed.discard(item["key"])
        self._late_edits.pop(item["key"], None)
        self.links.mark(*item["key"], item["time"], sender_id=item["sender"])

    async def _summary_done(self, job, about, ask):
        """Two lines into the caption of a posted voice message, if the bridge still posts there."""
        s = self._settings
        if not self._on() or not s.get("voice_summary") or s["chat_id"] != job["chat_id"]:
            logger.info("bridge: a voice summary was dropped (the bridge changed)")
            return
        head, line, tail = job["parts"]
        caption = _fit([head, line, VOICE_ABOUT.format(about), VOICE_ASK.format(ask) if ask else "", *tail],
                       LIMIT_CAPTION)
        for attempt in (1, 2):
            if self.links.post_of(*job["key"]) is None:  # its MAX message was deleted meanwhile
                logger.info("bridge: a voice summary was dropped (the message was deleted)")
                return
            try:
                await asyncio.wait_for(self._client.edit_caption(job["chat_id"], job["message_id"], caption),
                                       timeout=self._timeout)
                logger.info("bridge: a voice summary is in the caption")
                return
            except TelegramError as exc:
                if exc.status == 429 and attempt == 1:
                    await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                    continue
                logger.warning("bridge: a voice summary was not added (%s)", exc.status)
                return
            except Exception as exc:
                logger.warning("bridge: a voice summary was not added (%s)", type(exc).__name__)
                return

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
            dm = self._dm()
            item = self._next_item(now) if dm else self._queue[0]
            if item is None:  # every chat left waits for its topic
                await self._nap(max(min(self._deferred.values()) - now, 0.001))
                continue
            if item["sender"] is not None and self.links.left_out(item["sender"], item["time"]):
                self._drop_hidden()
                continue
            if item["key"] in self._doomed:  # deleted in MAX while a post of it failed
                self._drop(item)
                continue
            self._sending = item
            try:
                if dm:
                    await self._pump_dm(item)
                    continue
                if room == 1 and len(self._queue) > 1:
                    await self._post_summary()
                    continue
                message_id = await self._send(item, self._settings["thread_id"])
                if message_id is not None:
                    self._handled(item, message_id)
            finally:
                self._sending = None

    async def _post_summary(self):
        self._drop_hidden()
        items = list(self._queue)
        messages = [it for it in items if it["key"] is not None]
        if not messages:
            return
        who = list(dict.fromkeys(it["who"] for it in messages))
        text = SUMMARY.format(count=len(messages), per_minute=self._per_minute,
                              who=", ".join(who[:5]) + (" и другие" if len(who) > 5 else ""))
        message_id = await self._post(cut_utf16(text, LIMIT_UTF16), self._settings["thread_id"])
        if message_id is None:
            return
        self.links.post(self._settings["chat_id"], message_id)
        done = {id(it) for it in items}
        self._queue = deque(it for it in self._queue if id(it) not in done)
        for it in messages:
            self._queued.discard(it["key"])
            self.links.mark(*it["key"], it["time"], sender_id=it["sender"])
        logger.info("bridge: %d messages went into a summary", len(messages))

    # -- the direct chat: one topic per MAX chat (0.5.0) -------------------------------------
    def _next_item(self, now):
        """The first queued item whose chat does not wait for its topic, or None. A chat whose wait is
        over may get one new topic again (its topic may have been deleted twice)."""
        for chat_id in [c for c, until in self._deferred.items() if until <= now]:
            del self._deferred[chat_id]
            self._remade.discard(chat_id)
        return next((it for it in self._queue if it.get("chat") not in self._deferred), None)

    async def _nap(self, seconds):
        """Wait for the next chat whose topic may be tried again, or for anything newly queued."""
        self._wake.clear()
        nap = asyncio.ensure_future(self._sleep(seconds))
        wake = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({nap, wake}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (nap, wake):
                task.cancel()

    async def _load_given(self, tg):
        """Once a process: the names of the topics already there, so a namesake is told apart after a
        restart too. Oldest first, so a topic keeps the name it was given."""
        if self._given_loaded:
            return
        self._given_loaded = True
        for chat_id in self.links.current_chats(tg):
            await self._topic_name(chat_id)

    async def _pump_dm(self, item):
        chat_id = item["chat"]
        thread = await self._topic(chat_id)
        if thread is None:
            return
        if item.get("kind") == "seed":
            self._remove(item)
            if self._seed_listed and not any(it.get("kind") == "seed" for it in self._queue):
                self.links.put("seeded", str(self._settings["chat_id"]))
                logger.info("bridge: topics of recent chats are open")
            return
        # deleted in MAX, or its sender hidden, while its topic was being opened: never posted
        if item["key"] is not None and (item["key"] in self._doomed
                                        or self.links.left_out(item["sender"], item["time"])):
            return self._drop(item)
        message_id = await self._send(item, thread)
        if message_id is GONE:
            return self._gone(chat_id)
        if message_id is not None:
            self._handled(item, message_id)

    async def _topic(self, chat_id):
        """The topic of a MAX chat, made (and its first post posted) when needed; None: not now."""
        tg = self._settings["chat_id"]
        row = self.links.topic_of(tg, chat_id)
        name = None
        if row is None or chat_id in self._renew:
            await self._load_given(tg)
            name = await self._topic_name(chat_id)
            thread = await self._create(name)
            if thread is GONE:
                thread = await self._create(f"{name[:TOPIC_NAME - 4]} · 2")
            if thread is GONE:
                self._create_failed(chat_id)
                return None
            if thread is None:
                return None
            self._failed_creates.clear()
            self._renew.discard(chat_id)
            self.links.add_topic(tg, thread, chat_id)
            logger.info("bridge: a topic was opened")
            row = {"thread_id": thread, "intro_message_id": None}
        if row["intro_message_id"] is None:
            name = name or await self._topic_name(chat_id)
            text = (INTRO_GROUP.format(name=name[len(GROUP_MARK):]) if name.startswith(GROUP_MARK)
                    else INTRO.format(name=name))
            intro = await self._post(text, row["thread_id"])
            if intro is GONE:
                self._gone(chat_id)
                return None
            if intro is None:
                return None
            self.links.set_intro(tg, row["thread_id"], intro)
            self.links.post(tg, intro)
        if row.get("card_message_id") is None:
            card = await self._card(chat_id)
            if card is NO_CARD:  # a group
                self.links.set_card(tg, row["thread_id"], 0)
            elif card is not None:  # None: MAX did not answer now; the card comes with a later post
                posted = await self._post(card, row["thread_id"])
                if posted is GONE:
                    self._gone(chat_id)
                    return None
                if posted is None:
                    return None
                self.links.set_card(tg, row["thread_id"], posted)
                self.links.post(tg, posted)
                try:
                    await asyncio.wait_for(self._client.pin_chat_message(tg, posted, disable_notification=True),
                                           timeout=self._timeout)
                except Exception as exc:  # the card stays, unpinned; no retry
                    logger.warning("bridge: a card was not pinned (%s)", _why(exc))
        return row["thread_id"]

    async def _card(self, chat_id):
        """The card of the person of a dialog: their full names, phone number and profile link.
        `NO_CARD` for a group; None when MAX does not answer now (the card is not posted half empty)."""
        adapter = self._conn.adapter
        if adapter is None:
            return None
        chat = self._chats.get(chat_id)
        if chat is None:
            try:
                chat = await self._chat(adapter, chat_id)
            except Exception as exc:
                logger.warning("bridge: a chat lookup failed (%s)", type(exc).__name__)
                return None
        if chat is None:
            return None
        if _code(chat.get("type")) != "DIALOG":
            return NO_CARD
        me = adapter.me().get("id")
        others = [p for p in (chat.get("participants") or {}) if p != me]
        if not others:
            return NO_CARD
        try:
            users = await asyncio.wait_for(adapter.users([others[0]]), timeout=self._timeout)
        except Exception as exc:  # the card waits for the next try
            logger.warning("bridge: a card lookup failed (%s)", type(exc).__name__)
            return None
        person = next((u for u in users if u.get("id") == others[0]), None)
        if person is None:
            return None
        names = []
        for n in person.get("names") or []:
            parts = [p for p in (n.get("first_name"), n.get("last_name")) if isinstance(p, str) and p]
            full = " ".join(parts) or (n.get("name") if isinstance(n.get("name"), str) else "")
            full = visible(full.strip())
            if full and full not in names:
                names.append(full)
        line = "📇 " + (names[0] if names else NO_NAME)
        if len(names) > 1:
            line += " (также: " + ", ".join(names[1:]) + ")"
        lines = [line]
        if self._settings.get("contact_phone"):
            phone = person.get("phone")
            digits = str(phone).strip() if isinstance(phone, (int, str)) and not isinstance(phone, bool) else ""
            if digits:
                lines.append("📞 " + visible(digits if digits.startswith("+") else "+" + digits))
            else:
                lines.append("📞 MAX не показывает номер")
        link = person.get("link")  # the profile link: with the nickname when the person has one
        if isinstance(link, str) and link.strip().startswith("https://"):
            lines.append("🔗 " + visible(link.strip()))
        return "\n".join(lines)

    async def _create(self, name):
        try:
            return await asyncio.wait_for(self._client.create_forum_topic(self._settings["chat_id"], name),
                                          timeout=self._timeout)
        except TelegramError as exc:
            if exc.status == 429:
                logger.warning("bridge: telegram asked to wait %s s", exc.retry_after)
                await self._sleep(exc.retry_after if exc.retry_after is not None else 5)
                return None
            if exc.status in (400, 404):
                logger.warning("bridge: telegram did not open a topic (%s)", exc.status)
                return GONE
            if exc.status in REFUSED:
                self._telegram = "refused"
                logger.warning("bridge: telegram refused to open a topic (%s); waiting for new settings", exc.status)
                return None
            return await self._backoff(exc.status)
        except Exception as exc:
            return await self._backoff(type(exc).__name__)

    def _gone(self, chat_id):
        """Telegram refused the topic of a chat: a new topic once in this process, then the chat waits."""
        if chat_id in self._remade:
            return self._defer(chat_id)
        self._remade.add(chat_id)
        self._renew.add(chat_id)

    def _create_failed(self, chat_id):
        if chat_id not in self._failed_creates:
            self._failed_creates.append(chat_id)
        if len(self._failed_creates) >= CREATE_STREAK:
            self._telegram = "refused"
            logger.warning("bridge: topics of %d chats in a row were not opened; waiting for new settings",
                           len(self._failed_creates))
            return
        self._defer(chat_id)

    def _defer(self, chat_id):
        self._deferred[chat_id] = self._clock() + DEFER_SECONDS
        logger.warning("bridge: a chat waits for its topic (%d waiting)", len(self._deferred))

    async def _topic_name(self, chat_id):
        """The name of the topic of a MAX chat: the person, or 👥 and the group; told apart from a
        namesake by the end of an id."""
        adapter = self._conn.adapter
        chat = self._chats.get(chat_id)
        if chat is None and adapter is not None:
            try:
                chat = await self._chat(adapter, chat_id)
            except Exception as exc:
                logger.warning("bridge: a chat lookup failed (%s)", type(exc).__name__)
        tail = chat_id
        if chat is None:
            name = NO_NAME
        elif _code(chat.get("type")) == "DIALOG":
            me = adapter.me().get("id") if adapter is not None else None
            others = [p for p in (chat.get("participants") or {}) if p != me]
            tail = others[0] if others else chat_id
            name = await self._who(adapter, others[0]) if others else NO_NAME
        else:
            name = GROUP_MARK + visible(chat.get("title") or NO_TITLE)
        name = name[:TOPIC_NAME] or NO_NAME
        if self._given.get(name, chat_id) != chat_id:
            name = f"{name[:TOPIC_NAME - 8]} · {str(tail)[-4:]}"
        self._given.setdefault(name, chat_id)
        return name

    async def _seed(self):
        """Turning on in a direct chat: a topic (and its first post, no archive) for every dialog of the
        last `SEED_DAYS` days, from every page of the chat list, but hidden people and the chat with
        oneself. Topics already there are kept; `seeded` is stored once all are done, and then this does nothing.
        Without MAX it waits for `on_ready`."""
        adapter = self._conn.adapter
        if (adapter is None or not self._dm() or self.links.get("seeded") == str(self._settings["chat_id"])
                or any(it.get("kind") == "seed" for it in self._queue)):
            return
        tg, me = self._settings["chat_id"], adapter.me().get("id")
        border = int(self._clock() * 1000) - SEED_DAYS * 24 * 3600 * 1000
        marker, pushed, self._seed_listed = None, 0, False
        try:
            for _ in range(SEED_PAGES):
                page = await asyncio.wait_for(adapter.fetch_chats(marker=marker), timeout=self._timeout)
                if not page:
                    break
                for c in page:
                    if (not _int(c.get("id")) or _code(c.get("type")) != "DIALOG"
                            or (c.get("last_event_time") or 0) < border):
                        continue
                    others = [p for p in (c.get("participants") or {}) if p != me]
                    if not others or self.links.is_hidden(others[0]):
                        continue
                    self._chats.setdefault(c["id"], c)
                    topic = self.links.topic_of(tg, c["id"])
                    if topic is None or topic["intro_message_id"] is None:
                        self._push({"kind": "seed", "chat": c["id"], "key": None, "time": None, "who": None,
                                    "sender": None, "voice": None, "text": None})
                        pushed += 1
                oldest = min((c.get("last_event_time") or 0) for c in page)
                if oldest < border or oldest == marker:
                    break
                marker = oldest
        except Exception as exc:  # the next settings try again
            logger.warning("bridge: opening topics failed to list chats (%s)", type(exc).__name__)
            return
        self._seed_listed = True
        if not pushed:
            self.links.put("seeded", str(tg))
        logger.info("bridge: opening %d topics", pushed)

    async def say(self, args):
        """`bridge_say` (0.5.0): what the person wrote in a topic of the direct chat, from the plugin's
        hook: `accepted` (sent afterwards, to the MAX chat of the topic) or why not."""
        file = args.get("file") if isinstance(args, dict) else None
        ok = (isinstance(args, dict) and all(_int(args.get(k)) for k in SAY_FIELDS)
              and isinstance(args.get("text"), str) and (args.get("reply_to") is None or _int(args["reply_to"]))
              and (file is None or (isinstance(file, dict) and file.get("kind") in FILE_KINDS
                                    and isinstance(file.get("file_id"), str) and bool(file["file_id"])
                                    and (file.get("size") is None or _int(file["size"])))))
        if not ok:
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "tg_chat_id, thread_id, tg_message_id (integers), text (string), reply_to (integer "
                            "or null), file (null or kind, file_id, size)."}
        if not self._on() or not self._dm():
            return {"ok": False, "status": "bridge_not_ready",
                    "hint": "The sidecar has no settings of a direct chat yet; the plugin hands them over."}
        tg_chat_id, thread_id, tg_message_id = args["tg_chat_id"], args["thread_id"], args["tg_message_id"]
        key = f"tg:{tg_chat_id}:{tg_message_id}"
        if self._journal.last(key) is not None:
            return {"ok": True, "status": "duplicate"}
        topic = self.links.chat_of(tg_chat_id, thread_id) if tg_chat_id == self._settings["chat_id"] else None
        if topic is None or not topic["current"]:
            return {"ok": True, "status": "not_a_bridge_thread"}
        ids = {"source": "bridge", "chat_id": topic["max_chat_id"], "tg_chat_id": tg_chat_id,
               "tg_message_id": tg_message_id, "thread_id": thread_id}
        text = args["text"]
        if any(line.lstrip().startswith("!") for line in text.splitlines()):
            return self._refuse(key, ids, "command")
        if file is None and not text.strip():
            return self._refuse(key, ids, "empty")
        if file is not None and (file.get("size") or 0) > FILE_LIMIT:
            return self._refuse(key, ids, "too_big")
        if self._conn.adapter is None:
            return self._refuse(key, ids, "max_unavailable")
        target = None
        if args["reply_to"] is not None:
            found = self.links.lookup(tg_chat_id, args["reply_to"])
            if found is not None:
                if found["max_chat_id"] != topic["max_chat_id"]:
                    return self._refuse(key, ids, "other_chat")
                target = found["max_message_id"]
        self._journal.record(key, "accepted", **ids)
        self._replies.append({"key": key, "ids": ids, "text": text, "reply_to": target, "file": file})
        self._kick_replies()
        return {"ok": True, "status": "accepted"}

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
                or args.get("command") not in COMMANDS or type(args.get("block")) is not bool
                or not (args.get("thread_id") is None or _int(args["thread_id"]))):
            return {"ok": False, "status": "invalid_arguments",
                    "hint": "tg_chat_id, tg_message_id, reply_to (integers), command (hide|unhide), block (bool)."}
        if not self._on():
            return {"ok": False, "status": "bridge_not_ready",
                    "hint": "The sidecar has no bridge settings yet; the plugin hands them over."}
        if args["command"] == "delete":
            return self._take_delete(args)
        tg_chat_id, tg_message_id, hide = args["tg_chat_id"], args["tg_message_id"], args["command"] == "hide"
        thread = args.get("thread_id")
        target = self.links.sender_of(tg_chat_id, args["reply_to"])
        if target is None:
            return self._answer(tg_message_id, "not_a_bridge_message", thread)
        sender = target["sender_id"]
        if sender is None and target["max_chat_id"] is not None:
            sender = await self._sender_from_max(target["max_chat_id"], target["max_message_id"])
        if not _int(sender):
            return self._answer(tg_message_id, "unknown_sender", thread)
        outcome = self.links.apply(tg_chat_id, tg_message_id, sender, hide)
        if outcome == "duplicate":
            return {"ok": True, "status": "duplicate"}
        logger.info("bridge: a sender %s (%s)", "hidden" if hide else "shown", outcome)
        text = SAID[(args["command"], outcome)] + (SAID["block"] if hide and args["block"] else "")
        self._replies.append({"say": text, "sender": sender, "reply_to": tg_message_id, "thread_id": thread})
        self._kick_replies()
        return {"ok": True, "status": "done"}

    def _take_delete(self, args):
        """`!удалить` (0.8.0) on the person's own message of the topic: what can be told from the journal is
        answered here; MAX is asked afterwards (`_delete`), outside the hook's 2 s."""
        tg_chat_id, tg_message_id, thread = args["tg_chat_id"], args["tg_message_id"], args.get("thread_id")
        if not self.links.take_command(tg_chat_id, tg_message_id):
            return {"ok": True, "status": "duplicate"}
        key = f"tg:{tg_chat_id}:{args['reply_to']}"
        rec = self._journal.last(key) if self._journal is not None else None
        if (not self._dm() or not _int(thread) or rec is None or rec.get("source") != "bridge"
                or rec.get("thread_id") != thread):
            return self._answer(tg_message_id, "not_own_message", thread)
        state = rec["state"]
        if state == "deleted":
            return self._answer(tg_message_id, "already_deleted", thread)
        if state == "deleting":
            return self._answer(tg_message_id, "delete_busy", thread)
        if state in SENDING:
            return self._answer(tg_message_id, "still_sending", thread)
        if state == "sent_unverified":
            return self._answer(tg_message_id, "not_verified", thread)
        if state not in DELETABLE or not _int(rec.get("max_message_id")):
            return self._answer(tg_message_id, "not_sent", thread)
        # taken now, on disk: a second command finds it busy, and a restart before MAX is asked is not lost
        self._journal.record(key, "deleting", **_delete_ids(rec))
        self._replies.append({"delete": key, "was": state, "tg_chat_id": tg_chat_id, "reply_to": tg_message_id,
                              "thread_id": thread})
        self._kick_replies()
        return {"ok": True, "status": "accepted"}

    async def _delete(self, job):
        """Read the message back (hers, not too old, still there), delete it for everyone, read it back again:
        only a message MAX marks removed is called deleted. Anything that stops it before MAX is asked to delete
        puts the reply back as it was, so a later `!удалить` may try again."""
        key = job["delete"]
        ids = _delete_ids(self._journal.last(key))
        chat_id, message_id = ids["chat_id"], ids["max_message_id"]

        def answer(status):
            text = SAID[status]
            if status == "delete_not_done" and self._conn.status()["state"] in AWAY:
                text = "❌ Не удалено: " + AWAY[self._conn.status()["state"]]
            self._replies.append({"say": text, "sender": None, "reply_to": job["reply_to"],
                                  "thread_id": job["thread_id"]})

        def not_now(status=None):
            self._journal.record(key, job["was"], reason="delete_stopped", **ids)
            if status is not None:
                answer(status)

        async def read():
            adapter = self._conn.adapter
            if adapter is None:
                raise ConnectionError("MAX is away")
            return await asyncio.wait_for(adapter.get_message(chat_id, message_id), timeout=SEND_TIMEOUT)

        def removed(back):
            return back is not None and _code(back.get("status")) == "REMOVED"

        def bound():
            return self._on() and self._settings["chat_id"] == job["tg_chat_id"]

        if not bound():  # turned off or moved meanwhile
            logger.info("bridge: a deletion was dropped (the bridge changed)")
            return not_now()
        try:
            back = await read()
        except Exception as exc:
            logger.warning("bridge: a message to delete was not read (%s)", _why(exc))
            return not_now("delete_not_done")
        if removed(back):
            self._journal.record(key, "deleted", reason="already", **ids)
            return answer("already_deleted")
        if back is None:  # an empty answer is not "gone": nothing is known
            return not_now("delete_not_found")
        if (back.get("id") != message_id or back.get("chat_id") != chat_id
                or back.get("sender") != self._conn.status()["account_id"]):
            return not_now("not_own_message")
        if not _int(back.get("time")) or self._clock() * 1000 - back["time"] > DELETE_WINDOW_MS:
            return not_now("too_old")
        if not bound() or self._conn.adapter is None:  # again, right before the step that cannot be undone
            logger.info("bridge: a deletion was dropped (the bridge changed)")
            return not_now()
        try:
            await asyncio.wait_for(self._conn.adapter.delete_message(chat_id, message_id), timeout=SEND_TIMEOUT)
        except Exception as exc:  # an error answer or a lost answer: reading back tells
            logger.warning("bridge: deleting a message: %s", _why(exc))
        try:
            deleted = removed(await read())
        except Exception as exc:
            logger.warning("bridge: a deleted message was not read back (%s)", _why(exc))
            deleted = False
        state = "deleted" if deleted else "delete_unverified"
        self._journal.record(key, state, **ids)
        logger.info("bridge: a message of the topic was deleted in MAX (%s)", state)
        answer(state)

    def _answer(self, reply_to, status, thread=None):
        self._replies.append({"say": SAID[status], "sender": None, "reply_to": reply_to, "thread_id": thread})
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
        thread = job.get("thread_id") if job.get("thread_id") is not None else self._settings.get("thread_id")
        message_id = await asyncio.wait_for(
            self._client.send_message(chat_id, text, thread_id=thread, reply_to=job["reply_to"]),
            timeout=self._timeout)
        self.links.post(chat_id, message_id, sender_id=job["sender"])

    # -- edits and deletions in MAX (0.10.0) ------------------------------------------------
    def on_change(self, event):
        """An edit (`{"kind": "edit", "message": model_dump() with chat_id}`) or a deletion (`{"kind": "delete",
        "chat_id", "message_ids", "ttl"}`) from the adapter. Queued with the answers in the topic before any
        await, so the changes of one message are applied in the order MAX sent them."""
        if self._on() and isinstance(event, dict):
            self._replies.append({"change": event})
            self._kick_replies()

    async def _change(self, event):
        if not self._on():
            return
        if event.get("kind") == "edit" and isinstance(event.get("message"), dict):
            await self._edit(event["message"])
        elif (event.get("kind") == "delete" and _int(event.get("chat_id"))
              and isinstance(event.get("message_ids"), list)):
            for message_id in event["message_ids"]:
                if _int(message_id):
                    await self._unpost((event["chat_id"], message_id))

    def _queued_item(self, key):
        return next((it for it in self._queue if it["key"] == key), None) if key in self._queued else None

    def _editable(self, key):
        """The post of a MAX message whose text an edit may change, or None (none; a voice message, whose
        caption holds the summary, which is not kept; a post of 0.9, whose way is not known)."""
        post = self.links.post_of(*key)
        if post is not None and post["post_kind"] not in ("text", "media"):
            logger.info("bridge: an edit was not applied (%s post)", post["post_kind"] or "old")
            return None
        return post

    async def _edit(self, message):
        key = (message.get("chat_id"), message.get("id"))
        if not (_int(key[0]) and _int(key[1]) and _int(message.get("sender")) and _int(message.get("time"))):
            return
        if self.links.is_hidden(message["sender"]):  # nothing new reaches the topic from a hidden sender
            return
        if self._queued_item(key) is None and self._editable(key) is None:
            if key in self._preparing:  # about to be queued: corrected once its post is there
                self._late_edits[key] = message
            return  # else never posted: a summary, an upload with no answer, not the bridge's message
        adapter = self._conn.adapter
        chat = await self._chat(adapter, key[0]) if adapter is not None else None
        if chat is None:
            logger.warning("bridge: an edit was not applied (MAX away)")
            return
        new = await self._item(adapter, message, chat, edited=True)
        item = self._queued_item(key)  # again: the pump may have moved on meanwhile
        if item is not None and item is self._sending:  # its post may be on its way: corrected once there
            self._late_edits[key] = message
            return
        if item is not None:  # changed in place: the pump finds the same item
            item.pop("media", None)
            item.update(new)
            self._late_edits.pop(key, None)  # an older edit must not replace this one after the post
            return
        post = self._editable(key)
        if post is None:
            return
        chat_id, message_id = post["tg_chat_id"], post["tg_message_id"]
        if post["post_kind"] == "media":
            if not new.get("media"):  # media turned off since: the caption is left as it is
                logger.info("bridge: an edit was not applied (media off)")
                return
            text = new["media"]["caption"]
            done = await self._telegram_step(lambda: self._client.edit_caption(chat_id, message_id, text), "an edit")
        else:
            text = new["text"]
            done = await self._telegram_step(lambda: self._client.edit_text(chat_id, message_id, text), "an edit")
        if done:
            logger.info("bridge: an edit from MAX is in the post")

    async def _unpost(self, key):
        """A message deleted in MAX: never posted when still waiting, deleted right after its post when being
        posted; its post deleted when younger than 48 hours, else (or when Telegram refuses) its text replaced
        with a mark. The post is forgotten either way."""
        self._late_edits.pop(key, None)
        item = self._queued_item(key)
        if item is not None:
            if item is self._sending:
                self._doomed.add(key)
            else:
                self._drop(item)
            return
        post = self.links.post_of(*key)
        if post is None:
            if key in self._preparing:  # about to be queued: the pump drops it
                self._doomed.add(key)
            return  # else never posted: nothing to take back, and no row for it (its time is not known)
        chat_id, message_id = post["tg_chat_id"], post["tg_message_id"]
        if self._clock() - post["created"] < DELETE_POST_SECONDS and await self._telegram_step(
                lambda: self._client.delete_messages(chat_id, [message_id]), "deleting a post"):
            self.links.unlink(*key)
            logger.info("bridge: the post of a message deleted in MAX was deleted")
            return
        for kind in [post["post_kind"]] if post["post_kind"] else ["text", "media"]:
            edit = self._client.edit_text if kind == "text" else self._client.edit_caption
            if await self._telegram_step(lambda: edit(chat_id, message_id, DELETED_MARK), "marking a post deleted"):
                self.links.unlink(*key)
                logger.info("bridge: the post of a message deleted in MAX says it was deleted")
                return
        logger.warning("bridge: the post of a message deleted in MAX stays as it was")

    async def _telegram_step(self, make, what) -> bool:
        """One change of a post; True when Telegram took it. A 429 of up to `CHANGE_WAIT` s is waited out once,
        anything else is a code in the log."""
        for attempt in (1, 2):
            try:
                await asyncio.wait_for(make(), timeout=self._timeout)
                return True
            except TelegramError as exc:
                wait = exc.retry_after if exc.retry_after is not None else 5
                if exc.status == 429 and attempt == 1 and wait <= CHANGE_WAIT:
                    await self._sleep(wait)
                    continue
                logger.warning("bridge: %s failed (%s)", what, exc.status)
                return False
            except Exception as exc:  # a timeout, or the client failed in a way it should not
                logger.warning("bridge: %s failed (%s)", what, type(exc).__name__)
                return False
        return False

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
                elif "delete" in job:
                    await self._delete(job)
                elif "change" in job:
                    await self._change(job["change"])
                elif "down" in job:
                    await self._say_down(job["down"])
                else:
                    await self._report(job.get("report") or await self._send_reply(job))
            except Exception as exc:  # the journal has the outcome; only the answer in the topic is lost
                logger.warning("bridge: a reply was not answered (%s)", _why(exc))

    async def _send_reply(self, job):
        key, ids = job["key"], job["ids"]
        adapter = self._conn.adapter
        if adapter is None:
            return self._journal.record(key, "failed_before_send", reason="max_unavailable", **ids)
        fields = {k: ids[k] for k in ("source", "tg_chat_id", "tg_message_id", "thread_id") if k in ids}
        attachment = None
        file = job.get("file")
        if file is not None:  # fetched before the send starts: a failure here is a plain "not sent"
            try:
                data, path = await asyncio.wait_for(self._client.get_file(file["file_id"], FILE_LIMIT),
                                                    timeout=MEDIA_TIMEOUT)
            except Exception as exc:
                logger.warning("bridge: a file of the topic was not fetched (%s)", _why(exc))
                return self._journal.record(key, "failed_before_send", reason="file_failed", **ids)
            name = path.rsplit("/", 1)[-1] or "file"
            if file["kind"] == "voice" and self._voice_out is not None:
                converted = await self._voice_out(data)
                if converted is not None:
                    data, name = converted, "voice.ogg"
            attachment = {"kind": file["kind"], "data": data, "name": name,
                          "duration": ogg_seconds(data) if file["kind"] == "voice" else None}
        await deliver(adapter, self._journal, key, chat_id=ids["chat_id"], text=job["text"],
                      reply_to=job["reply_to"], canonical=(job["text"], []), literal=True,
                      account_id=self._conn.status()["account_id"],
                      timeout=MEDIA_TIMEOUT if attachment else SEND_TIMEOUT, fields=fields,
                      label="bridge reply", attachment=attachment)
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
        away = AWAY.get(self._conn.status()["state"])
        if state == "failed_before_send" and record.get("reason") == "max_unavailable" and away:
            text = "❌ Не отправлено: " + away
        thread = record.get("thread_id") if record.get("thread_id") is not None else self._settings.get("thread_id")
        try:
            answer_id = await asyncio.wait_for(
                self._client.send_message(chat_id, text, thread_id=thread, reply_to=message_id),
                timeout=self._timeout)
            if _int(answer_id):
                self.links.post(chat_id, answer_id)
        except Exception as exc:
            logger.warning("bridge: an outcome was not posted (%s)", _why(exc))

    async def close(self):
        self._closed = True  # `asyncio.wait_for` of Python 3.11 may lose a cancellation: `_read_again` ends by this
        if self._summaries is not None:
            await self._summaries.close()
        for task in (self._task, self._reply_task, self._again):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        await self._drop_client()
        self.links.close()
