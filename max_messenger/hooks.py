"""Hooks. Each returns fast: a slow or failing hook blocks the agent's tools or holds a message.

- `pre_tool_call`: every tool but `max_send_confirm` → None at once. For a live draft of this
  session → `approve` with a key unique to the draft, so a saved "always" never matches the next one.
- `post_approval_response`: a human approved that key → evidence for that draft only.
- `pre_gateway_dispatch`: in the configured bridge topic, a reply to a bridge post (a row of the
  sidecar's `bridge.db`, read here without waiting on the sidecar) is taken (`skip`), so neither the
  reply nor the MAX text it quotes reaches the model. A reply by a person in
  `bridge.allowed_user_ids` goes to the sidecar (`bridge_reply`, 2 s at most), which sends it to MAX
  and shows the outcome on the reply; anyone else's reply goes nowhere. When the sidecar cannot
  answer, the hook says "not sent" in the topic itself (`notice`). Hermes hands a message to the
  model when this hook raises, so inside the bridge topic a failure still answers `skip`. Any
  message first kicks the hand-over of the bridge settings to the sidecar (`bridge.Sync.kick`: at
  most every ten minutes, in a thread, never raises).
"""
from pathlib import Path
from typing import Callable

from ..sidecar import links
from . import bridge as bridge_settings
from . import client, gate, notice, preview
from .drafts import Drafts

BRIDGE_DB = "bridge.db"
CALL_TIMEOUT = 2.0
TEXT_TYPES = {"text", "command"}  # Hermes MessageType values without media
TAKEN = {"accepted", "duplicate", "refused", "not_a_bridge_message"}  # the sidecar answers these itself
NOT_SENT = "❌ Не отправлено: мост в MAX сейчас не работает. Ответьте ещё раз позже."
NOT_READY = "❌ Не отправлено: мост в MAX ещё запускается. Ответьте ещё раз через минуту."
SKIP = {"action": "skip", "reason": "max_bridge"}


def make_hooks(get_data_dir: Callable[[], Path], get_config: Callable, *, drafts: Drafts,
               facts: Callable[[], dict] = gate.session_facts,
               log: Callable[..., None] = lambda *a, **k: None, sync=None,
               call: Callable = client.call, notify: Callable = None) -> dict:
    notify = notify or notice.Notifier(bridge_settings.hermes_secret)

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

    def _hand_over(bridge, event, reply_to: int, reply_id):
        """The reply of an allowed person → the sidecar; when it cannot answer, say so in the topic."""
        media = bool(getattr(event, "media_urls", None)) or (
            str(getattr(getattr(event, "message_type", None), "value", "text")) not in TEXT_TYPES)
        args = {"tg_chat_id": bridge["chat_id"], "tg_message_id": reply_id, "reply_to": reply_to,
                "text": str(getattr(event, "text", "") or ""), "media": media}
        answer = call(get_data_dir(), "bridge_reply", args, CALL_TIMEOUT)
        status = answer.get("status") if isinstance(answer, dict) else None
        log("bridge_reply", status=status, media=media)
        if status in TAKEN:
            return
        if status == "bridge_not_ready" and sync is not None:
            sync.kick(force=True)
        notify(bridge, reply_id, NOT_READY if status == "bridge_not_ready" else NOT_SENT)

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
        reply_to = bridge_settings.number(getattr(event, "reply_to_message_id", None))
        if reply_to is None:
            return None
        try:
            if links.find(Path(get_data_dir()) / BRIDGE_DB, bridge["chat_id"], reply_to) is None:
                return None
            user_id = str(getattr(source, "user_id", "") or "")
            reply_id = bridge_settings.number(getattr(event, "message_id", None))
            if user_id in bridge["allowed_user_ids"] and reply_id is not None:
                _hand_over(bridge, event, reply_to, reply_id)
            else:
                log("bridge_reply", status="not_allowed")
        except Exception as exc:  # fail closed inside the bridge topic: see the module docstring
            log("bridge_hook_error", error_type=type(exc).__name__)
        return SKIP

    return {"pre_tool_call": pre_tool_call, "post_approval_response": post_approval_response,
            "pre_gateway_dispatch": pre_gateway_dispatch}
