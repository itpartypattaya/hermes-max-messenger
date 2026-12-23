"""What a person sees before a send: the preview in the chat and the summary on the approval card.

Names and quotes come from other people: control, format (bidi, zero-width) and line/paragraph
separator characters are shown as visible codes (`sidecar/text.py`), so a name cannot add lines or
reorder the text around it. The message text itself is shown exactly as it will be sent.
"""
import datetime

from ..sidecar.text import utf16_len, visible  # noqa: F401 - utf16_len is used by tools.py

LIMIT_UTF16 = 3000  # Telegram counts UTF-16 units and allows 4096; the rest is room for its markup
CARD_NAME_CHARS = 60
_TYPES = {"DIALOG": "личный чат", "CHAT": "группа", "CHANNEL": "канал"}
_ATTACHMENTS = {"PHOTO": "фото", "FILE": "файл", "VIDEO": "видео", "AUDIO": "голосовое", "STICKER": "стикер",
                "CONTACT": "контакт", "SHARE": "ссылка", "LOCATION": "геопозиция"}


def _title(chat: dict) -> str:
    return visible(chat.get("title")) if chat.get("title") else "без названия"


def short_number(draft_id: str) -> str:
    return "#" + draft_id[:6]


def preview(draft: dict, text: str) -> str:
    """The preview of a `prepare` answer of the sidecar; ends with the exact text."""
    chat = draft["chat"]
    kind = _TYPES.get(chat.get("type"), "чат")
    if chat.get("type") == "CHAT" and chat.get("participants"):
        kind += f", участников: {chat['participants']}"
    lines = [f"MAX · черновик {short_number(draft['draft_id'])}",
             f"Кому: {_title(chat)} ({kind}, chat_id {chat['chat_id']})"]
    reply = draft.get("reply_to")
    if reply:
        quote = visible(" ".join(str(reply.get("text") or "").split()))
        lines.append(f"В ответ на: {visible(reply.get('sender_name') or 'неизвестно')}: «{quote}»")
    if draft.get("warning") == "recent_uncertain_send":
        lines.append("⚠️ За последние сутки в этот чат была отправка с неясным исходом. "
                     "Проверьте переписку, прежде чем подтверждать.")
    lines.append("Отправится только после подтверждения на карточке.")
    return "\n".join(lines) + "\n\n" + text


def _kind(chat: dict) -> str:
    kind = _TYPES.get(chat.get("type"), "чат")
    if chat.get("type") == "CHAT" and chat.get("participants"):
        kind += f", участников: {chat['participants']}"
    return kind


def forward_preview(draft: dict) -> str:
    """The preview of a `prepare_forward` answer (0.8.0): where from, by whom, what, then where to. A text
    of another person is one line here, cut by the sidecar; names and texts are made visible."""
    chat, source = draft["chat"], draft["source"]
    sender = visible(source.get("sender_name") or "неизвестно")
    when = ""
    if source.get("time"):  # in the time zone of the machine, which may not be the person's: its offset is shown
        at = datetime.datetime.fromtimestamp(source["time"] / 1000).astimezone()
        when = f", {at:%d.%m %H:%M} (UTC{at.isoformat()[-6:]})"
    text = visible(" ".join(str(source.get("text") or "").split()))
    what = f"«{text}»" if text else "без текста"
    attachments = [_ATTACHMENTS.get(a, "вложение") for a in source.get("attachments") or []]
    if attachments:
        what += " + " + ", ".join(attachments)
    lines = [f"MAX · пересылка, черновик {short_number(draft['draft_id'])}",
             f"Откуда: {_title(source)} ({_kind(source)}) · {sender}{when}",
             f"Что: {what}",
             f"Куда: {_title(chat)} ({_kind(chat)}, chat_id {chat['chat_id']})"]
    if draft.get("warning") == "recent_uncertain_send":
        lines.append("⚠️ За последние сутки в этот чат была отправка с неясным исходом. "
                     "Проверьте переписку, прежде чем подтверждать.")
    lines.append("Перешлётся только после подтверждения на карточке.")
    return "\n".join(lines)


def story_caption(draft: dict) -> str:
    """The caption of the story picture shown before the card (0.9.0): the link whole, the site it leads to
    (a punycode host decoded and flagged), who sees it and for how long."""
    lines = [f"MAX · сторис, черновик {short_number(draft['draft_id'])}",
             "Картинка сторис — эта: ровно она и выйдет."]
    if draft.get("warning") == "recent_uncertain_send":
        lines.append("⚠️ За последние сутки была публикация сторис с неясным исходом — проверьте сторис в MAX, "
                     "прежде чем подтверждать.")
    link = draft.get("link")
    if link:
        lines.append(f"Ссылка: {visible(link['url'])}")
        site = f"Сайт: {visible(link['host_shown'])}"
        if link.get("punycode"):
            site += f" ⚠️ адрес записан в punycode ({visible(link['host'])}) — проверьте, что это нужный сайт"
        lines.append(site)
    else:
        lines.append("Без ссылки.")
    lines.append("Видят: контакты аккаунта в MAX, 48 часов.")
    lines.append("Опубликуется только после подтверждения на карточке.")
    return "\n".join(lines)


def card(draft_id: str, title, length: int, kind: str = "send") -> str:
    """The summary on the approval card: one line, at most 400 characters."""
    name = visible(title) if title else "без названия"
    if len(name) > CARD_NAME_CHARS:  # a site keeps its end: "hh.ru.<…>.evil.com" must show "evil.com"
        name = ("…" + name[-(CARD_NAME_CHARS - 1):] if kind == "story"
                else name[:CARD_NAME_CHARS - 1] + "…")
    if kind == "story":
        return (f"MAX: опубликовать сторис (черновик {short_number(draft_id)}) → {name}. Видят контакты, 48 ч. "
                f"Картинка — сообщением выше.")
    if kind == "forward":
        return (f"MAX: переслать сообщение (черновик {short_number(draft_id)}) → {name}. "
                f"Откуда и что — сообщением выше.")
    return (f"MAX: отправить черновик {short_number(draft_id)} → {name} ({length} симв.). "
            f"Полный текст — сообщением выше.")
