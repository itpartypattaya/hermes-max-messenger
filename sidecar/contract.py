"""Exceptions of the contract between the sidecar core and the MAX adapter (`max_adapter.py`).

The core never imports PyMax. The adapter turns what PyMax raises into `AuthRequired`, `NotSent` and `NotUploaded`; any other
exception from a send means the outcome is unknown.
"""


class AuthRequired(Exception):
    """No saved session, or MAX refused it. Only `hermes max-messenger login` in a terminal fixes it."""


class NotSent(Exception):
    """MAX explicitly refused the message: it was certainly not delivered."""


class NotUploaded(Exception):
    """MAX did not take the attachment of a message: the message was not sent (0.5.0)."""


class TelegramError(Exception):
    """Telegram did not take a post. `status`: the HTTP code, None when Telegram was not reached;
    `retry_after`: the pause in seconds Telegram asked for (429); `timed_out`: no answer in time, so the
    request may have reached Telegram and the post may be there (0.6.0).

    The message is only the code: the request URL holds the bot token."""

    def __init__(self, status, retry_after=None, timed_out=False):
        super().__init__(f"telegram {status}")
        self.status, self.retry_after, self.timed_out = status, retry_after, timed_out
