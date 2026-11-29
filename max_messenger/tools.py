"""Tool handlers. In 0.1.0 they only report what is missing; nothing is read from MAX or sent."""
import json
from pathlib import Path
from typing import Callable

from . import client

SEND_TOOLS = ("max_send_draft", "max_send_confirm")
READ_TOOLS = ("max_me", "max_chats", "max_history", "max_status")


def make_handlers(get_data_dir: Callable[[], Path], get_config: Callable) -> dict:
    """Handlers keyed by tool name. `get_data_dir` resolves the per-profile data dir on each call."""

    def state() -> dict:
        try:
            return client.probe(get_data_dir())
        except FileNotFoundError:
            # plugin_data_dir() raises it when the bound profile was deleted or renamed.
            return {"status": "profile_unavailable",
                    "hint": "The Hermes profile of this session no longer exists."}

    def read_tool(args: dict, **kwargs) -> str:
        return json.dumps(state())

    def send_tool(args: dict, **kwargs) -> str:
        if not get_config("send_enabled", default=False):
            return json.dumps({"status": "send_disabled",
                               "hint": "Sending is off (`send_enabled: false` in plugin settings)."})
        return json.dumps({"status": "send_unavailable",
                           "hint": "This version of max-messenger cannot send yet."})

    handlers = {name: read_tool for name in READ_TOOLS}
    handlers.update({name: send_tool for name in SEND_TOOLS})
    return handlers
