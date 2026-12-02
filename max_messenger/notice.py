"""The hook's own answer in the bridge topic, for when the sidecar cannot give one.

A reply to a bridge post is kept from the model whatever happens; when the sidecar is down, hung or
has no bridge settings yet, nobody else can tell the person it was not sent. One `sendMessage` to
the Bot API (standard library only), in a thread, so the gateway never waits for it; it never
raises and never logs the URL (the token is part of it).
"""
import hashlib
import json
import logging
import secrets
import threading
import urllib.request
from pathlib import Path

from ..sidecar.telegram import API, message_payload

TOKEN_NAME = "TELEGRAM_BOT_TOKEN"
TIMEOUT = 10
PHOTO_TIMEOUT = 20
CAPTION_LIMIT = 1024  # Telegram's limit for the caption of a photo
logger = logging.getLogger("max_messenger.notice")


def _post(token: str, body: dict):
    request = urllib.request.Request(f"{API}/bot{token}/sendMessage", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=TIMEOUT):  # noqa: S310 - a fixed https URL
        pass


def send_photo(token, chat_id, thread_id, path, caption, *, digest=None, opener=urllib.request.urlopen) -> bool:
    """Show a picture with its caption in a chat (and topic) through the Bot API (0.9.0, the story preview):
    True only when Telegram says ok. With `digest`, only the very picture the sidecar froze is shown. Never
    raises; never logs the URL (the token is part of it)."""
    try:
        if not isinstance(token, str) or not token.strip():
            logger.warning("max-messenger story preview: no bot token")
            return False
        data = Path(path).read_bytes()
        if digest is not None and hashlib.sha256(data).hexdigest() != digest:
            logger.warning("max-messenger story preview: the picture changed after the draft; not shown")
            return False
        boundary = secrets.token_hex(16)
        fields = {"chat_id": str(chat_id), "caption": caption}
        if thread_id not in (None, ""):
            fields["message_thread_id"] = str(thread_id)
        body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
                        + v.encode("utf-8") + b"\r\n" for k, v in fields.items())
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="story.jpg"\r\n'
                 f"Content-Type: image/jpeg\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(f"{API}/bot{token.strip()}/sendPhoto", data=body, method="POST",
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with opener(request, timeout=PHOTO_TIMEOUT) as answer:  # noqa: S310 - a fixed https URL
            return json.loads(answer.read().decode("utf-8")).get("ok") is True
    except Exception as exc:
        logger.warning("max-messenger story preview failed: %s", type(exc).__name__)
        return False


def _thread(fn):
    threading.Thread(target=fn, name="max-bridge-notice", daemon=True).start()


class Notifier:
    def __init__(self, get_secret, *, post=_post, spawn=_thread):
        self._get_secret, self._post, self._spawn = get_secret, post, spawn

    def __call__(self, bridge: dict, reply_to: int, text: str, thread_id=None):
        """Answer `reply_to` with `text` in the bridge topic, or in `thread_id` (a topic of the direct
        chat, 0.5.0). Never raises."""
        try:
            token = self._get_secret(TOKEN_NAME)  # the secret scope is the caller's: read it here
            if not isinstance(token, str) or not token.strip():
                logger.warning("max-messenger bridge notice: no bot token")
                return
            body = message_payload(bridge["chat_id"], text, bridge["thread_id"] if thread_id is None else thread_id,
                                   reply_to)

            def send():
                try:
                    self._post(token.strip(), body)
                except Exception as exc:
                    logger.warning("max-messenger bridge notice failed: %s", type(exc).__name__)
            self._spawn(send)
        except Exception as exc:
            logger.warning("max-messenger bridge notice failed: %s", type(exc).__name__)
