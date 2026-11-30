"""What a person sees before a send: the preview in the chat and the summary on the approval card.

Names and quotes come from other people: control, format (bidi, zero-width) and line/paragraph
separator characters are shown as visible codes, so a name cannot add lines or reorder the text
around it. The message text itself is shown exactly as it will be sent.
"""
import unicodedata

LIMIT_UTF16 = 3000  # Telegram counts UTF-16 units and allows 4096; the rest is room for its markup
CARD_NAME_CHARS = 60
_HIDDEN = {"Cc", "Cf", "Zl", "Zp"}
_TYPES = {"DIALOG": "личный чат", "CHAT": "группа", "CHANNEL": "канал"}


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def visible(text) -> str:
    """A string from another person, safe to put on one line of a preview."""
    return "".join(f"\\u{ord(c):04x}" if unicodedata.category(c) in _HIDDEN else c for c in str(text))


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


def card(draft_id: str, title, length: int) -> str:
    """The summary on the approval card: one line, at most 400 characters."""
    name = visible(title) if title else "без названия"
    if len(name) > CARD_NAME_CHARS:
        name = name[:CARD_NAME_CHARS - 1] + "…"
    return (f"MAX: отправить черновик {short_number(draft_id)} → {name} ({length} симв.). "
            f"Полный текст — сообщением выше.")
