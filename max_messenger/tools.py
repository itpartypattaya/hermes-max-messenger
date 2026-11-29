"""Tool handlers.

The read tools ask the sidecar (gate first, then the setup check, then one call within its own
deadline). The send tools still run the probe path of 0.2.0 (gate, draft, preview in chat, human
approval) and never send to MAX; sending is plan step 7.
"""
import json
from pathlib import Path
from typing import Callable

from . import client, gate
from .drafts import Drafts

SEND_TOOLS = ("max_send_draft", "max_send_confirm")
# tool → (sidecar operation, the arguments it may pass on)
READ_TOOLS = {
    "max_me": ("me", ()),
    "max_chats": ("chats", ("before_ms",)),
    "max_history": ("history", ("chat_id", "before_ms")),
    "max_status": ("status", ()),
}
CALL_TIMEOUT = 10.0  # the sidecar gives MAX 8 s per operation
ENVELOPE = ("proto", "id")
PREVIEW_LIMIT_UTF16 = 3000


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def preview_text(draft_id: str, chat_id: int, text: str) -> str:
    return (f"MAX draft #{draft_id[:6]} → chat {chat_id}\n"
            f"Probe build: nothing will be sent to MAX.\n\n{text}")


def _ok(result) -> bool:
    """`ctx.post_message` result counts as delivered only when it says so positively."""
    get = result.get if isinstance(result, dict) else (lambda k, d=None: getattr(result, k, d))
    return get("ok", False) is True and get("delivered", True) is not False


def make_handlers(get_data_dir: Callable[[], Path], get_config: Callable, *,
                  drafts: Drafts, post_message: Callable[[str], object],
                  facts: Callable[[], dict] = gate.session_facts,
                  log: Callable[..., None] = lambda *a, **k: None,
                  call: Callable = client.call) -> dict:
    """Handlers keyed by tool name. `get_data_dir` resolves the per-profile data dir on each call."""

    def ask_sidecar(op: str, args: dict) -> dict:
        try:
            data_dir = get_data_dir()
        except FileNotFoundError:
            # plugin_data_dir() raises it when the bound profile was deleted or renamed.
            return {"status": "profile_unavailable",
                    "hint": "The Hermes profile of this session no longer exists."}
        setup = client.setup_state(data_dir)
        if setup["status"] != "ok":
            return setup
        resp = call(data_dir, op, args, CALL_TIMEOUT)
        return {k: v for k, v in resp.items() if k not in ENVELOPE}

    def refused(tool: str):
        current = facts()
        reason = gate.refusal(current, get_config)
        if reason:
            log("gate_refused", tool=tool, reason=reason,
                platform=(current or {}).get("platform"), chat_type=(current or {}).get("chat_type"))
            return current, json.dumps({"status": "refused", "reason": reason})
        return current, None

    def read_tool_for(name):
        op, allowed = READ_TOOLS[name]

        def read_tool(args: dict, **kwargs) -> str:
            _, refusal = refused(name)
            if refusal:
                return refusal
            passed = {k: args[k] for k in allowed if isinstance(args, dict) and k in args}
            return json.dumps(ask_sidecar(op, passed), ensure_ascii=False)
        return read_tool

    def send_draft(args: dict, **kwargs) -> str:
        current, refusal = refused("max_send_draft")
        if refusal:
            return refusal
        if not get_config("send_enabled", default=False):
            return json.dumps({"status": "send_disabled",
                               "hint": "Sending is off (`send_enabled: false` in plugin settings)."})
        chat_id, text = args.get("chat_id"), args.get("text")
        if not isinstance(chat_id, int) or isinstance(chat_id, bool) or not isinstance(text, str) or not text.strip():
            return json.dumps({"status": "invalid_arguments", "hint": "Need an integer chat_id and non-empty text."})
        if utf16_len(preview_text("0" * 16, chat_id, text)) > PREVIEW_LIMIT_UTF16:
            return json.dumps({"status": "too_long", "hint": "Split the message into shorter parts."})
        draft = drafts.create(current["session_key"], chat_id, text)
        preview = preview_text(draft.draft_id, chat_id, text)
        result = post_message(preview)
        log("preview_posted", draft=draft.draft_id[:6], result_type=type(result).__name__,
            ok=getattr(result, "ok", None) if not isinstance(result, dict) else result.get("ok"),
            delivered=getattr(result, "delivered", None) if not isinstance(result, dict) else result.get("delivered"),
            error=getattr(result, "error", None) if not isinstance(result, dict) else result.get("error"),
            preview_utf16=utf16_len(preview))
        if not _ok(result):
            drafts.drop(draft.draft_id)
            return json.dumps({"status": "preview_failed",
                               "hint": "The preview did not reach the chat, so there is nothing to confirm."})
        return json.dumps({"status": "draft_ready", "draft_id": draft.draft_id,
                           "next": "Call max_send_confirm with this draft_id; a human confirms it there."})

    def send_confirm(args: dict, **kwargs) -> str:
        current, refusal = refused("max_send_confirm")
        if refusal:
            return refusal
        if not get_config("send_enabled", default=False):
            return json.dumps({"status": "send_disabled",
                               "hint": "Sending is off (`send_enabled: false` in plugin settings)."})
        draft_id = args.get("draft_id")
        draft = drafts.consume_approved(draft_id, current["session_key"]) if isinstance(draft_id, str) else None
        log("confirm_handler", draft=str(draft_id)[:6], evidence=draft is not None)
        if draft is None:
            return json.dumps({"status": "not_confirmed",
                               "hint": "No human confirmation for this draft. Create a new draft."})
        return json.dumps({"status": "probe_confirmed", "sent": False,
                           "hint": "Confirmed by a human. This probe build does not send to MAX."})

    handlers = {name: read_tool_for(name) for name in READ_TOOLS}
    handlers["max_send_draft"] = send_draft
    handlers["max_send_confirm"] = send_confirm
    return handlers
