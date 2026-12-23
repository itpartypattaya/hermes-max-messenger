"""The only module that imports PyMax (2.5.0). Thin on purpose: it is checked live, not in unit tests.

Contract with the core (`session.Connection`), see also `contract.py`:
- `await connect()` restores the saved session only. No session or a refused token → `AuthRequired`;
  PyMax never asks for a code or a QR (`relogin=False`, an AuthFlow that refuses).
- `me() → model_dump()` of the own user (`id`, `names`, ...).
- When the connection ends without our `close()` (server closed it, network error), the adapter
  calls `on_disconnect()` once, in its own task. PyMax does not reconnect (`reconnect=False`):
  the core does, restore-only, with its own pauses.
- Reading (`fetch_chats`, `fetch_history`, `users`) returns `model_dump()` dicts; the core picks
  the fields. Sending: `chat`, `get_message`, `send_message`, `canonical` (plan step 7). The link of
  a file attachment: `file_url` (0.6.0).
- Incoming messages: `on_message(model_dump())` with `chat_id`, each in its own task, so a handler
  that asks MAX for names does not wait inside PyMax's dispatch.
- Edits and deletions (0.10.0): `on_change(event)`, a plain call made inside PyMax's dispatch, so the
  changes of one message reach the bridge in the order MAX sent them. An edit is
  `{"kind": "edit", "message": model_dump() with chat_id}`; a deletion is
  `{"kind": "delete", "chat_id", "message_ids", "ttl"}`, ids only: the deleted text never leaves here.
- Edits, deletions, read marks and range deletions (opcode 140) also go to the observer (0.9.1).
"""
import asyncio
import contextvars
import importlib
import logging
import pkgutil
from pathlib import Path

import pydantic
import pymax.types
from pymax import ExtraConfig, WebClient
from pymax.exceptions import ApiError, PyMaxError, UploadError
from pymax.files import File, Photo, Video, Voice
from pymax.formatting.markdown import Formatter
from pymax.protocol.enums import Opcode
from pymax.types.domain.attachments.sticker import StickerAttachment

from .contract import AuthRequired, NotSent, NotUploaded
from . import observe

log = logging.getLogger("max_messenger.sidecar.adapter")
SESSION_NAME = "session.db"
# What PyMax 2.5.0 itself treats as a revoked login token (`App._is_invalid_login_token_error`).
_REVOKED = ("FAIL_LOGIN_TOKEN", "FAIL_LOGOUT_ALL")



def _attachment(item):
    """A PyMax file of an attachment the bridge sends (0.5.0): a Telegram audio file goes as a file."""
    kind, data, name = item["kind"], item["data"], item.get("name") or "file"
    if kind == "photo":
        return Photo(data, name=name)
    if kind == "video":
        return Video(data, name=name)
    if kind == "voice":
        if item.get("duration") is None:
            raise NotUploaded()
        return Voice(data, name=name, duration=item["duration"])
    return File(data, name=name)

def _models_holding(model) -> list:
    """The PyMax models whose schema holds `model`, found by walking `pymax.types`."""
    found = set()
    for info in pkgutil.walk_packages(pymax.types.__path__, "pymax.types."):
        try:
            module = importlib.import_module(info.name)
        except Exception:  # a module PyMax itself does not load here is not ours to fix
            continue
        for value in vars(module).values():
            if (isinstance(value, type) and issubclass(value, pydantic.BaseModel) and value is not model
                    and model.__name__ in repr(getattr(value, "__pydantic_core_schema__", ""))):
                found.add(value)
    return sorted(found, key=lambda m: (m.__module__, m.__name__))


def relax_sticker_time() -> int:
    """PyMax 2.5.0 bug #116 (open since 30.11.2026): a sticker without `time` (sent from a third-party MAX app) as
    the last message of any chat breaks the whole login, since `StickerAttachment.time` is required and the login
    answer carries the last messages of all chats. `time` becomes optional (0), and every model holding a sticker
    is rebuilt, as many rounds as there are such models, so the change reaches the outermost one (checked in the
    venv 03.12.2026: 5 models, 0.07 s). Returns how many were rebuilt; 0 once PyMax has fixed it itself."""
    field = StickerAttachment.model_fields.get("time")
    if field is None or not field.is_required():
        return 0
    holders = _models_holding(StickerAttachment)
    field.default = 0
    StickerAttachment.model_rebuild(force=True)
    for _ in holders:
        for model in holders:
            model.model_rebuild(force=True)
    log.info("PyMax #116: a sticker without time no longer breaks the login (%d models rebuilt)", len(holders))
    return len(holders)


relax_sticker_time()

_literal = contextvars.ContextVar("max_messenger_literal", default=False)
_format_markdown = Formatter.format_markdown


def _format_unless_literal(text):
    return (text, []) if _literal.get() else _format_markdown(text)


# PyMax 2.5.0 takes every text as markdown (`MessageService._prepare_message`), with no way to turn that off or
# to escape a sign: "5*6*7" reaches MAX as "567". `send_message(literal=True)` turns it off for its own task.
Formatter.format_markdown = staticmethod(_format_unless_literal)


class _RestoreOnly:
    """AuthFlow that never signs in: PyMax calls it only when there is no saved session."""

    async def authenticate(self, app):
        raise AuthRequired()


def _is_revoked(exc) -> bool:
    return (isinstance(exc, ApiError) and exc.opcode == Opcode.LOGIN
            and any(code in (exc.error, exc.message) for code in _REVOKED))


class MaxAdapter:
    def __init__(self, session_dir, *, on_message=None, on_change=None, on_disconnect, connect_timeout=60.0):
        self._session_dir = Path(session_dir)
        self._on_message = on_message
        self._on_change = on_change
        self._on_disconnect = on_disconnect
        self._connect_timeout = connect_timeout
        self._client = None
        self._task = None
        self._closing = False
        self._reported = False
        self._background = set()

    async def connect(self):
        self._client = WebClient(
            session_name=SESSION_NAME,
            work_dir=str(self._session_dir),
            extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
            auth_flow=_RestoreOnly(),
        )
        ready = asyncio.Event()

        @self._client.on_start()
        async def _started(*args):
            ready.set()

        if self._on_message is not None:
            @self._client.on_message()
            async def _incoming(message, *args):
                self._spawn(self._on_message({**message.model_dump(), "chat_id": message.chat_id}))

        self._client.on_message_edit()(self._edited)
        self._client.on_message_delete()(self._deleted)
        self._client.on_message_read()(self._read)
        self._client.on_raw()(self._raw)

        self._task = asyncio.create_task(self._client.start())
        waiter = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait({self._task, waiter}, timeout=self._connect_timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if ready.is_set() and not self._task.done():
            self._task.add_done_callback(self._ended)
            return
        if not self._task.done():
            await self.close()
            raise TimeoutError("restore took too long")
        exc = None if self._task.cancelled() else self._task.exception()
        self._closing = True
        if isinstance(exc, AuthRequired) or _is_revoked(exc):
            raise AuthRequired()
        raise exc if exc is not None else ConnectionError("the connection ended during restore")

    # The observer (0.9.1, `observe.py`): only whose event it is and how many ids reach it, never the
    # ids, the text or the deleted message itself.
    def _own(self, user_id) -> bool:
        me = self._client.me
        return me is not None and user_id == me.contact.id

    async def _edited(self, message, *args):
        observe.observer.edit(own=self._own(message.sender))
        if self._on_change is not None:
            self._on_change({"kind": "edit", "message": {**message.model_dump(), "chat_id": message.chat_id}})

    async def _deleted(self, event, *args):
        own = None if event.message is None else self._own(event.message.sender)
        observe.observer.delete(own=own, ids=len(event.message_ids), ttl=event.ttl)
        if self._on_change is not None:
            self._on_change({"kind": "delete", "chat_id": event.chat_id, "message_ids": list(event.message_ids),
                             "ttl": event.ttl})

    async def _read(self, event, *args):
        observe.observer.read(event.chat_id, own=self._own(event.user_id), mark=event.mark,
                              unread=event.set_as_unread)

    async def _raw(self, frame, *args):
        if frame.opcode == Opcode.NOTIF_MSG_DELETE_RANGE:
            observe.observer.delete_range()

    def me(self) -> dict:
        """`model_dump()` of the account's own user (`id`, `names`, ...); the core picks fields."""
        me = self._client.me if self._client is not None else None
        return me.contact.model_dump() if me is not None else {}

    # Reading. Plain `model_dump()` dicts: `sidecar/read.py` builds the whitelist of the answer.
    async def fetch_chats(self, marker=None) -> list:
        return [c.model_dump() for c in await self._client.fetch_chats(marker=marker)]

    async def fetch_history(self, chat_id, from_time=None, backward=30) -> list:
        messages = await self._client.fetch_history(chat_id, from_time=from_time, backward=backward)
        return [m.model_dump() for m in messages]

    async def users(self, ids) -> list:
        return [u.model_dump() for u in await self._client.get_users(list(ids)) if u is not None]

    # Sending (`sidecar/send.py`).
    async def chat(self, chat_id):
        """`model_dump()` of the chat, or None when MAX does not give it to this account."""
        try:
            return (await self._client.get_chat(chat_id)).model_dump()
        except PyMaxError:  # "Chat not found in response", or the server refused (ApiError)
            return None

    async def get_message(self, chat_id, message_id):
        message = await self._client.get_message(chat_id, message_id)
        return message.model_dump() if message is not None else None

    async def file_url(self, chat_id, message_id, file_id):
        """`{"url", "unsafe"}` of a file attachment (0.6.0), or None when MAX gives none. The URL is signed
        and lives a day (checked live 02.12.2026); for a forwarded file the ids of the outer message work."""
        found = await self._client.get_file_by_id(chat_id, message_id, file_id)
        return None if found is None else {"url": found.url, "unsafe": found.unsafe}

    async def send_message(self, chat_id, text, reply_to=None, attachment=None, literal=False) -> dict:
        """Hands the original text to PyMax, which formats markdown itself, or with `literal` leaves it as it
        is (each call runs in a task of its own, so the setting ends with it). An error answer of the
        server (`ApiError`) means MAX did not take the message: `NotSent`. Anything else (timeout,
        lost connection, an answer PyMax cannot read) leaves the outcome unknown and propagates.

        `attachment` (0.5.0): `{"kind", "data", "name", "duration"}`. PyMax 2.5.0 uploads it inside
        `send_message`, before the message goes (`MessageService._upload_attachments`), and wraps any
        failure of the upload in `UploadError`: then the message was not sent (`NotUploaded`). A voice
        needs its length, or PyMax asks TinyTag, which the venv does not have."""
        _literal.set(literal)
        if attachment is None:
            try:
                message = await self._client.send_message(chat_id, text, reply_to)
            except ApiError:
                raise NotSent() from None
            return message.model_dump()
        try:
            message = await self._client.send_message(chat_id, text or None, reply_to,
                                                      attachments=[_attachment(attachment)])
        except UploadError:
            raise NotUploaded() from None
        except ApiError:
            raise NotSent() from None
        return message.model_dump()

    async def forward_message(self, chat_id, message_id, source_chat_id) -> dict:
        """Forward one message to `chat_id` (0.8.0): the new message of the account, `link` of type FORWARD.
        An error answer of the server is `NotSent`; anything else leaves the outcome unknown, as a send."""
        try:
            message = await self._client.forward_message(chat_id, message_id, source_chat_id)
        except ApiError:
            raise NotSent() from None
        return message.model_dump()

    async def send_story(self, data, link=None) -> dict:
        """Publish a story of the account (0.9.0): a photo for 48 hours, the link as PyMax 2.5.0 places it.
        Not taking the picture is `NotUploaded`, an error answer `NotSent`; anything else leaves it unknown."""
        try:
            found = await self._client.send_story(Photo(bytes(data), name="story.jpg"), link=link)
        except UploadError:
            raise NotUploaded() from None
        except ApiError:
            raise NotSent() from None
        return found.model_dump()

    async def story(self, story_id):
        """`model_dump()` of one story of the account, or None (0.9.0)."""
        me = self._client.me
        owner = me.contact.id if me is not None else None
        found = await self._client.get_stories_by_id(owner, [story_id]) if owner is not None else []
        return found[0].model_dump() if found else None

    async def delete_message(self, chat_id, message_id):
        """Delete one own message for everyone (0.8.0, `!удалить`). PyMax 2.5.0 answers only "taken"
        (`MSG_DELETE`): the caller reads the message back to know the outcome."""
        await self._client.delete_message(chat_id, [message_id], for_me=False)

    @staticmethod
    def canonical(text):
        """What PyMax makes of the text before sending: (clean text, formatting elements)."""
        clean, elements = Formatter.format_markdown(text)
        return clean, [e.model_dump() for e in elements]

    def _spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _ended(self, task):
        if not task.cancelled() and task.exception() is not None:
            log.warning("connection ended: %s", type(task.exception()).__name__)
        if self._closing or self._reported:
            return
        self._reported = True
        self._spawn(self._on_disconnect())

    async def close(self):
        self._closing = True
        if self._client is not None:
            await self._client.close()
        if self._task is not None and not self._task.done():
            done, _ = await asyncio.wait({self._task}, timeout=10)
            if not done:
                self._task.cancel()
