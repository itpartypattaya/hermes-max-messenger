"""Hooks. Each returns fast: a slow or failing hook blocks the agent's tools or holds a message.

- `pre_tool_call`: every tool but `max_send_confirm` → None at once. For a live draft of this
  session → `approve` with a key unique to the draft, so a saved "always" never matches the next one.
- `post_approval_response`: a human approved that key → evidence for that draft only.
- `pre_gateway_dispatch`: only messages in the configured bridge topic that reply to a known bridge
  message are taken (`skip`), so neither the reply nor the MAX text it quotes reaches the model.
  Hermes hands a message to the model when this hook raises, so inside the bridge topic a failure
  still answers `skip`. Any message first kicks the hand-over of the bridge settings to the sidecar
  (`bridge.Sync.kick`: at most every ten minutes, in a thread, never raises).
"""
import json
from pathlib import Path
from typing import Callable

from . import bridge as bridge_settings
from . import gate, preview
from .drafts import Drafts

BRIDGE_IDS_FILE = "bridge_probe.json"


def _bridge_message_ids(data_dir: Path) -> set[str]:
    try:
        data = json.loads((data_dir / BRIDGE_IDS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    return {str(x) for x in data.get("message_ids", [])}


def make_hooks(get_data_dir: Callable[[], Path], get_config: Callable, *, drafts: Drafts,
               facts: Callable[[], dict] = gate.session_facts,
               log: Callable[..., None] = lambda *a, **k: None, sync=None) -> dict:

    def pre_tool_call(tool_name="", args=None, task_id="", **kwargs):
        if tool_name != "max_send_confirm":
            return None
        current = facts()
        reason = gate.refusal(current, get_config, sending=True)
        if reason:
            return {"action": "block", "message": f"MAX: not allowed here ({reason})."}
        if not gate.switch(get_config, "send_enabled"):
            return {"action": "block", "message": "MAX: sending is off in the plugin settings."}
        draft_id = (args or {}).get("draft_id")
        draft = drafts.pending(draft_id, current["session_key"]) if isinstance(draft_id, str) else None
        log("confirm_hook", draft=str(draft_id)[:6], found=draft is not None,
            kwargs=sorted(kwargs))
        if draft is None:
            return {"action": "block", "message": "MAX: this draft is unknown or expired. Create a new one."}
        return {"action": "approve", "message": preview.card(draft.draft_id, draft.title, draft.length),
                "rule_key": f"max_send:{draft.draft_id}"}

    def post_approval_response(pattern_key="", choice="", **kwargs):
        approved = drafts.record_approval(str(pattern_key or ""), str(choice or ""))
        if str(pattern_key or "").startswith("plugin_rule:max_send:"):
            log("approval_response", choice=choice, approved=approved is not None,
                pattern_key_ok=True, kwargs=sorted(kwargs))
        return None

    def pre_gateway_dispatch(event=None, gateway=None, session_store=None, **kwargs):
        if sync is not None:
            try:
                sync.kick()
            except Exception as exc:  # kick never raises; this guards the hook that sees every message
                log("bridge_kick_error", error_type=type(exc).__name__)
        bridge = bridge_settings.settings(get_config)
        if not bridge["enabled"]:
            return None
        source = getattr(event, "source", None)
        thread = "" if bridge["thread_id"] is None else str(bridge["thread_id"])
        if (str(getattr(source, "chat_id", "")) != str(bridge["chat_id"])
                or str(getattr(source, "thread_id", "") or "") != thread):
            return None
        reply_to = getattr(event, "reply_to_message_id", None)
        if not reply_to:
            return None
        try:
            if str(reply_to) not in _bridge_message_ids(get_data_dir()):
                return None
            user_id = str(getattr(source, "user_id", "") or "")
            log("bridge_reply", allowed=user_id in bridge["allowed_user_ids"], user_id=user_id,
                reply_to=str(reply_to), own=getattr(event, "reply_to_is_own_message", None),
                has_text=bool(getattr(event, "text", "")), media=len(getattr(event, "media_urls", []) or []),
                message_id=getattr(event, "message_id", None))
        except Exception as exc:  # fail closed inside the bridge topic: see the module docstring
            log("bridge_hook_error", error_type=type(exc).__name__)
        return {"action": "skip", "reason": "max_bridge"}

    return {"pre_tool_call": pre_tool_call, "post_approval_response": post_approval_response,
            "pre_gateway_dispatch": pre_gateway_dispatch}
