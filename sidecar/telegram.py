"""Telegram Bot API for the bridge. Thin on purpose: the HTTP part is checked live, not in unit tests.

Text goes as JSON; a voice message (OGG/Opus from MAX) as multipart `sendVoice`, a photo or a file
(0.6.0) as multipart `sendPhoto` / `sendDocument`, all with a plain caption.

The token is part of every request URL, so nothing here logs a URL or the text of an exception:
`TelegramError` carries only the HTTP code and the pause Telegram asked for, or that no answer came in
time (`timed_out`: the post may be there). aiohttp comes with the sidecar venv (a PyMax dependency) and
is imported only when a client is made.
"""
import asyncio

from .contract import TelegramError
from .media import photo_name

API = "https://api.telegram.org"
VOICE_TIMEOUT = 60.0  # an upload of a few MB; text calls keep the short timeout
FILE_TIMEOUT = 60.0   # a download of a file a person sent, up to 20 MB
UPLOAD_TIMEOUT = 120.0  # an upload of a photo or a file from MAX, up to 50 MB


def message_payload(chat_id: int, text: str, thread_id=None, reply_to=None) -> dict:
    """`sendMessage` body: plain text (no `parse_mode`), no link previews (Telegram would fetch URLs
    of other people's messages), into the topic when there is one."""
    body = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if thread_id is not None:
        body["message_thread_id"] = thread_id
    if reply_to is not None:
        body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return body


def reaction_payload(chat_id: int, message_id: int, emoji: str) -> dict:
    """`setMessageReaction` body: one plain emoji (a bot may use only those of the Bot API list)."""
    return {"chat_id": chat_id, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": emoji}]}


def voice_fields(chat_id: int, caption: str, thread_id=None, duration=None) -> dict:
    """`sendVoice` form fields besides the file: plain caption (no `parse_mode`), into the topic when
    there is one, the length in whole seconds when known."""
    fields = {"chat_id": str(chat_id), "caption": caption}
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if duration is not None:
        fields["duration"] = str(duration)
    return fields


def upload_fields(chat_id: int, caption: str, thread_id=None) -> dict:
    """`sendPhoto` / `sendDocument` form fields besides the file: plain caption, into the topic when
    there is one."""
    fields = {"chat_id": str(chat_id), "caption": caption}
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    return fields


def caption_payload(chat_id: int, message_id: int, caption: str) -> dict:
    """`editMessageCaption` body: plain caption (no `parse_mode`); a topic needs no thread id here."""
    return {"chat_id": chat_id, "message_id": message_id, "caption": caption}


def text_payload(chat_id: int, message_id: int, text: str) -> dict:
    """`editMessageText` body (0.10.0): plain text without a link preview, like the post itself (an edit
    without `link_preview_options` would add one)."""
    return {"chat_id": chat_id, "message_id": message_id, "text": text,
            "link_preview_options": {"is_disabled": True}}


def error_from(status, body) -> TelegramError:
    """The error of a failed call: the HTTP code and `parameters.retry_after` of a 429."""
    retry_after = None
    if isinstance(body, dict) and isinstance(body.get("parameters"), dict):
        value = body["parameters"].get("retry_after")
        if type(value) is int and value >= 0:  # noqa: E721
            retry_after = value
    return TelegramError(status, retry_after=retry_after)


class Telegram:
    def __init__(self, token: str, *, timeout: float = 10.0):
        self._token = token
        self._timeout = timeout
        self._session = None

    async def _call(self, method: str, body: dict = None, *, form=None, timeout=None) -> dict:
        import aiohttp
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self._timeout))
        extra = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout is not None else {}
        payload = {"data": form} if form is not None else {"json": body}
        try:
            async with self._session.post(f"{API}/bot{self._token}/{method}", **payload, **extra) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    data = None
        except aiohttp.ConnectionTimeoutError:  # a TimeoutError too, but no connection: nothing went out
            raise TelegramError(None) from None
        except asyncio.TimeoutError:  # the request went out and no answer came: the post may be there
            raise TelegramError(None, timed_out=True) from None
        except Exception:  # network, TLS: Telegram was not reached
            raise TelegramError(None) from None
        if status != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            raise error_from(status, data)
        return data.get("result")

    async def send_message(self, chat_id: int, text: str, thread_id=None, reply_to=None) -> int:
        result = await self._call("sendMessage", message_payload(chat_id, text, thread_id, reply_to))
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if type(message_id) is not int:  # noqa: E721
            raise TelegramError(200)
        return message_id

    async def send_voice(self, chat_id: int, voice: bytes, caption: str, thread_id=None, duration=None) -> int:
        import aiohttp
        form = aiohttp.FormData()
        for name, value in voice_fields(chat_id, caption, thread_id, duration).items():
            form.add_field(name, value)
        form.add_field("voice", voice, filename="voice.ogg", content_type="audio/ogg")
        result = await self._call("sendVoice", form=form, timeout=VOICE_TIMEOUT)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if type(message_id) is not int:  # noqa: E721
            raise TelegramError(200)
        return message_id

    async def _upload(self, method: str, field: str, data, filename: str, fields: dict) -> int:
        import aiohttp
        form = aiohttp.FormData(quote_fields=False)  # else a file name goes as percent codes (%D0%A0…)
        for name, value in fields.items():
            form.add_field(name, value)
        form.add_field(field, data, filename=filename, content_type="application/octet-stream")
        result = await self._call(method, form=form, timeout=UPLOAD_TIMEOUT)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if type(message_id) is not int:  # noqa: E721
            raise TelegramError(200)
        return message_id

    async def send_photo(self, chat_id: int, photo, caption: str, thread_id=None) -> int:
        return await self._upload("sendPhoto", "photo", photo, photo_name(photo),
                                  upload_fields(chat_id, caption, thread_id))

    async def send_document(self, chat_id: int, document, filename: str, caption: str, thread_id=None) -> int:
        return await self._upload("sendDocument", "document", document, filename,
                                  upload_fields(chat_id, caption, thread_id))

    async def create_forum_topic(self, chat_id: int, name: str) -> int:
        """A new topic in a direct chat with the bot (Threaded Mode) or a forum: its thread id."""
        result = await self._call("createForumTopic", {"chat_id": chat_id, "name": name})
        thread_id = result.get("message_thread_id") if isinstance(result, dict) else None
        if type(thread_id) is not int:  # noqa: E721
            raise TelegramError(200)
        return thread_id

    async def pin_chat_message(self, chat_id: int, message_id: int, disable_notification: bool = True):
        """Pin a message; in a topic of a direct chat it is the topic's pinned message."""
        await self._call("pinChatMessage", {"chat_id": chat_id, "message_id": message_id,
                                            "disable_notification": disable_notification})

    async def get_file(self, file_id: str, max_bytes: int):
        """(the bytes, Telegram's file path) of a file a person sent the bot; at most `max_bytes`
        (a bot may fetch 20 MB). Anything else raises `TelegramError` (None: not reached)."""
        import aiohttp
        result = await self._call("getFile", {"file_id": file_id})
        path = result.get("file_path") if isinstance(result, dict) else None
        size = result.get("file_size") if isinstance(result, dict) else None
        if not isinstance(path, str) or not path or (type(size) is int and size > max_bytes):  # noqa: E721
            raise TelegramError(200)
        data = bytearray()
        try:
            async with self._session.get(f"{API}/file/bot{self._token}/{path}", allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=FILE_TIMEOUT)) as resp:
                if resp.status != 200:
                    raise TelegramError(resp.status)
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise TelegramError(413)
        except TelegramError:
            raise
        except Exception:  # network, timeout, TLS: the URL holds the token, so no text of it
            raise TelegramError(None) from None
        return bytes(data), path

    async def edit_caption(self, chat_id: int, message_id: int, caption: str):
        await self._call("editMessageCaption", caption_payload(chat_id, message_id, caption))

    async def edit_text(self, chat_id: int, message_id: int, text: str):
        await self._call("editMessageText", text_payload(chat_id, message_id, text))

    async def delete_messages(self, chat_id: int, message_ids):
        """`deleteMessages`; anything but `True` is an error. The bridge itself keeps to posts under 48 hours."""
        if await self._call("deleteMessages", {"chat_id": chat_id, "message_ids": list(message_ids)}) is not True:
            raise TelegramError(200)

    async def set_reaction(self, chat_id: int, message_id: int, emoji: str):
        await self._call("setMessageReaction", reaction_payload(chat_id, message_id, emoji))

    async def close(self):
        if self._session is not None:
            await self._session.close()
            self._session = None
