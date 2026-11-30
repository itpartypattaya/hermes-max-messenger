"""Text from other people, made safe for one line a person reads: the send preview, the approval card,
the first line of a bridge post. Shared by the plugin (`max_messenger.preview`) and the sidecar.

Control, format (bidi, zero-width) and line/paragraph separator characters become visible codes, so
a name cannot add lines or reorder the text around it.
"""
import unicodedata

_HIDDEN = {"Cc", "Cf", "Zl", "Zp"}


def utf16_len(text: str) -> int:
    """Length as Telegram counts it."""
    return len(text.encode("utf-16-le")) // 2


def visible(text) -> str:
    """A string from another person, safe to put on one line."""
    return "".join(f"\\u{ord(c):04x}" if unicodedata.category(c) in _HIDDEN else c for c in str(text))


def cut_utf16(text: str, units: int) -> str:
    """The longest start of `text` within `units` UTF-16 units, never splitting a character."""
    out, used = [], 0
    for c in text:
        used += 2 if ord(c) > 0xFFFF else 1
        if used > units:
            break
        out.append(c)
    return "".join(out)
