"""The hook's own answer in the bridge topic, for when the sidecar cannot give one.

A reply to a bridge post is kept from the model whatever happens; when the sidecar is down, hung or
has no bridge settings yet, nobody else can tell the person it was not sent. One `sendMessage` to
the Bot API (standard library only), in a thread, so the gateway never waits for it; it never
raises and never logs the URL (the token is part of it).
"""
import json
import logging
import threading
import urllib.request

from ..sidecar.telegram import API, message_payload

TOKEN_NAME = "TELEGRAM_BOT_TOKEN"
TIMEOUT = 10
logger = logging.getLogger("max_messenger.notice")


def _post(token: str, body: dict):
    request = urllib.request.Request(f"{API}/bot{token}/sendMessage", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=TIMEOUT):  # noqa: S310 - a fixed https URL
        pass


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
