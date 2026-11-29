"""Exceptions of the contract between the sidecar core and the MAX adapter (`max_adapter.py`).

The core never imports PyMax. The adapter turns what PyMax raises into these two; any other
exception from a send means the outcome is unknown.
"""


class AuthRequired(Exception):
    """No saved session, or MAX refused it. Only `hermes max-messenger login` in a terminal fixes it."""


class NotSent(Exception):
    """MAX explicitly refused the message: it was certainly not delivered."""
