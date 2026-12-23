"""Hooks. Each returns fast: a slow or failing hook blocks the agent's tools or holds a message.
Hermes calls all three on the thread it is on; for `pre_gateway_dispatch` that is the event loop of the
whole gateway, so what it reads or asks goes to a worker thread.

- `pre_tool_call`: every tool but `max_send_confirm` → None at once. For a live draft of this
  session → `approve` with a key unique to the draft, so a saved "always" never matches the next one.
- `post_approval_response`: a human approved that key → evidence for that draft only.
- `pre_gateway_dispatch`: in the configured bridge topic, a reply to a bridge post (a row of the
  sidecar's `bridge.db`, read here without waiting on the sidecar) is taken (`skip`), so neither the
  reply nor the MAX text it quotes reaches the model. A reply by a person in
  `bridge.allowed_user_ids` goes to the sidecar (`bridge_reply`, 2 s at most), which sends it to MAX
  and shows the outcome on the reply; anyone else's reply goes nowhere. When the sidecar cannot
  answer, the hook says "not sent" or "unknown" in the topic itself (`notice`). With the bridge switched
  off its posts are still there: a reply to one is taken too, and the person hears that nothing went. Hermes hands a message to the
  model when this hook raises, so inside the bridge topic a failure still answers `skip`. Any
  message first kicks the hand-over of the bridge settings to the sidecar (`bridge.Sync.kick`: at
  most every ten minutes, in a thread, never raises).
  An async hook in two steps. Is it the bridge's? The chat and the topic tell most messages apart at
  once; the rest needs `bridge.db`, read in a worker thread that the hook waits for. Talking to the
  sidecar comes after the answer, in the background: while a hook runs, Hermes holds the session of
  the topic busy, and a `/skill` command typed into a busy session goes to the model past this hook
  (Hermes 0.23.4 and 1.0.6, `_busy_skill_turn`), so the hook must not wait those 2 s. Messages of one
  topic keep their order in both steps; a topic never waits for another one.
  A reply that starts with "!" is a command and never goes to MAX: `!скрыть` / `!блок` / `!вернуть`
  by a person in `bridge.moderator_ids` (or `allowed_user_ids`) go to the sidecar
  (`bridge_command`); anything else after "!" gets a hint. A reply to another post of the bot (gap
  note, summary, answers; kept in `bridge.db` since 0.4.0) is taken too, so it never reaches the model.
- What goes to MAX is the person's own reply (`event.raw_message`), not what the Telegram adapter made
  of it (checked on Hermes 0.23.4): a reply to a post with media gets that media cached into
  `media_urls`, the event retyped and a note with a file path added to its text; text messages sent
  within 1.5 s are glued into one event. So "media" is the reply's own attachment, the text is its
  own text, and a glued event sends nothing (the person is asked to send replies one by one). Any line
  starting with "!" keeps the whole message from MAX.
"""
import asyncio
from functools import partial
from pathlib import Path
from typing import Callable

from ..sidecar import links
from . import bridge as bridge_settings
from . import client, dm, gate, notice, preview
from .drafts import Drafts

BRIDGE_DB = "bridge.db"
CALL_TIMEOUT = 2.0
TEXT_TYPES = {"text", "command"}  # Hermes MessageType values without media
TAKEN = {"accepted", "duplicate", "refused", "not_a_bridge_message"}  # the sidecar answers these itself
NOT_SENT = "❌ Не отправлено: мост в MAX сейчас не работает. Ответьте ещё раз позже."
NOT_READY = "❌ Не отправлено: мост в MAX ещё запускается. Ответьте ещё раз через минуту."
COMMANDS = {"!скрыть": ("hide", False), "!блок": ("hide", True), "!вернуть": ("unhide", False)}
COMMAND_TAKEN = {"done", "duplicate", "unknown_sender", "not_a_bridge_message"}  # answered by the sidecar
HINT = ("❓ Не понял команду. Ответом на сообщение из MAX: !скрыть — больше не показывать отправителя в мосте, "
        "!вернуть — показывать снова. Сообщения с «!» в MAX не уходят.")
COMMAND_NOT_DONE = "❌ Команда не выполнена: мост в MAX сейчас не работает. Повторите позже."
COMMAND_NOT_READY = "❌ Команда не выполнена: мост в MAX ещё запускается. Повторите через минуту."
GLUED = ("❌ Не отправлено: несколько сообщений пришли почти одновременно и склеились. Отправьте ответы "
         "по одному, с паузой в пару секунд.")
TYPED_ATTR = "_telegram_typed_text"  # Telegram adapter of Hermes 0.23.4: the text typed, before media notes
OWN_MEDIA = ("photo", "voice", "audio", "video", "document", "sticker", "video_note", "animation", "contact",
             "location", "poll")
BOT_POST = ("ℹ️ Это служебное сообщение моста, в MAX ничего не ушло. Чтобы ответить человеку, "
            "ответьте на его сообщение из MAX.")
SKIP = {"action": "skip", "reason": "max_bridge"}


def _reply_of(event):
    """(the text of the turn as typed, the reply's own text or None without `raw_message`, own media)."""
    typed = getattr(event, TYPED_ATTR, None)
    if not isinstance(typed, str):
        typed = str(getattr(event, "text", "") or "")
    raw = getattr(event, "raw_message", None)
    if raw is None or not hasattr(raw, "text"):
        media = bool(getattr(event, "media_urls", None)) or (
            str(getattr(getattr(event, "message_type", None), "value", "text")) not in TEXT_TYPES)
        return typed, None, media
    own = dm.own_text(raw)
    media = any(getattr(raw, kind, None) for kind in OWN_MEDIA)  # a message without a photo has photo=()
    return typed, own, media


def make_hooks(get_data_dir: Callable[[], Path], get_config: Callable, *, drafts: Drafts,
               facts: Callable[[], dict] = gate.session_facts,
               log: Callable[..., None] = lambda *a, **k: None, sync=None,
               call: Callable = client.call, notify: Callable = None) -> dict:
    notify = notify or notice.Notifier(bridge_settings.hermes_secret)
    lanes = {}  # topic → (lock of the lookup, lock of the hand-over): asyncio locks are first come, first served
    background = set()  # the loop keeps only weak references to tasks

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
        if draft.kind == "story" and not gate.switch(get_config, "stories_enabled"):
            return {"action": "block", "message": "MAX: stories are off in the plugin settings."}
        return {"action": "approve", "message": preview.card(draft.draft_id, draft.title, draft.length, draft.kind),
                "rule_key": f"max_send:{draft.draft_id}"}

    def post_approval_response(pattern_key="", choice="", **kwargs):
        approved = drafts.record_approval(str(pattern_key or ""), str(choice or ""))
        if str(pattern_key or "").startswith("plugin_rule:max_send:"):
            log("approval_response", choice=choice, approved=approved is not None,
                pattern_key_ok=True, kwargs=sorted(kwargs))
        return None

    def _ask(op, args):
        """The status the sidecar answers with; None when the request itself failed: the person still hears it."""
        try:
            answer = call(get_data_dir(), op, args, CALL_TIMEOUT)
        except Exception as exc:
            log("bridge_hook_error", error_type=type(exc).__name__)
            return None
        return answer.get("status") if isinstance(answer, dict) else None

    def _hand_over(bridge, text: str, media: bool, reply_to: int, reply_id):
        """The reply of an allowed person → the sidecar; when it cannot answer, say so in the topic."""
        args = {"tg_chat_id": bridge["chat_id"], "tg_message_id": reply_id, "reply_to": reply_to,
                "text": text, "media": media}
        status = _ask("bridge_reply", args)
        log("bridge_reply", status=status, media=media)
        if status in TAKEN:
            return
        if status == "bridge_not_ready" and sync is not None:
            sync.kick(force=True)
        notify(bridge, reply_id, NOT_READY if status == "bridge_not_ready"
               else dm.UNKNOWN if status in ("sidecar_timeout", "sidecar_lost")
               else dm.not_done(status, otherwise=NOT_SENT))

    def _command(bridge, text: str, reply_to: int, reply_id: int):
        """A "!" reply of a moderator: a known command → the sidecar; anything else → a hint."""
        known = COMMANDS.get(text.strip().lower())
        if known is None:
            log("bridge_command", status="unknown")
            notify(bridge, reply_id, HINT)
            return
        command, block = known
        args = {"tg_chat_id": bridge["chat_id"], "tg_message_id": reply_id, "reply_to": reply_to,
                "command": command, "block": block}
        status = _ask("bridge_command", args)
        log("bridge_command", status=status, command=command)
        if status in COMMAND_TAKEN:
            return
        if status == "bridge_not_ready" and sync is not None:
            sync.kick(force=True)
        notify(bridge, reply_id, COMMAND_NOT_READY if status == "bridge_not_ready"
               else dm.not_done(status, "Команда не выполнена", COMMAND_NOT_DONE))

    def _reply_in_topic(event, bridge, reply_to: int, defer):
        """The group layout, in a worker thread: whether a reply in the bridge topic is the bridge's. What the
        sidecar has to be asked is given to `defer`."""
        try:
            target = links.find_target(Path(get_data_dir()) / BRIDGE_DB, bridge["chat_id"], reply_to)
            if target is None:
                return None
            user_id = str(getattr(event.source, "user_id", "") or "")
            reply_id = bridge_settings.number(getattr(event, "message_id", None))
            if not bridge["enabled"]:
                log("bridge_reply", status="disabled")
                if user_id in bridge["moderator_ids"] and reply_id is not None:  # everyone allowed is one too
                    notify(bridge, reply_id, dm.DISABLED)
                return SKIP
            text, own, media = _reply_of(event)
            if any(line.lstrip().startswith("!") for line in text.splitlines()):
                if user_id in bridge["moderator_ids"] and reply_id is not None:
                    defer(partial(_command, bridge, text, reply_to, reply_id))
                else:
                    log("bridge_command", status="not_allowed")
            elif target["kind"] == "post":
                if user_id in bridge["allowed_user_ids"] and reply_id is not None:
                    notify(bridge, reply_id, BOT_POST)
                log("bridge_reply", status="bot_post")
            elif user_id in bridge["allowed_user_ids"] and reply_id is not None:
                if own is not None and own.strip() != text.strip():
                    log("bridge_reply", status="glued")
                    notify(bridge, reply_id, GLUED)
                else:
                    defer(partial(_hand_over, bridge, text if own is None else own, media, reply_to, reply_id))
            else:
                log("bridge_reply", status="not_allowed")
        except Exception as exc:  # fail closed inside the bridge topic: see the module docstring
            log("bridge_hook_error", error_type=type(exc).__name__)
        return SKIP

    async def _in_background(turn, job):
        """One hand-over to the sidecar (it says itself what came of it), after those of the topic before it."""
        try:
            async with turn:
                await asyncio.to_thread(job)
        except Exception as exc:
            log("bridge_hook_error", error_type=type(exc).__name__)

    async def pre_gateway_dispatch(event=None, gateway=None, session_store=None, **kwargs):
        if sync is not None:
            try:
                sync.kick()
            except Exception as exc:  # kick never raises; this guards the hook that sees every message
                log("bridge_kick_error", error_type=type(exc).__name__)
        bridge = bridge_settings.settings(get_config)
        source = getattr(event, "source", None)
        jobs = []
        if bridge["layout"] == "dm":  # the rule of the direct chat holds whatever `enabled` says
            if str(getattr(source, "chat_id", "")) != str(bridge["chat_id"]):
                return None

            def look():
                return dm.handle(event, bridge, data_dir=get_data_dir(), call=call, notify=notify, sync=sync, log=log,
                                 defer=jobs.append)
        else:
            if bridge["chat_id"] is None:
                return None
            thread = "" if bridge["thread_id"] is None else str(bridge["thread_id"])
            if (str(getattr(source, "chat_id", "")) != str(bridge["chat_id"])
                    or str(getattr(source, "thread_id", "") or "") != thread):
                return None
            reply_to = bridge_settings.number(getattr(event, "reply_to_message_id", None))
            if reply_to is None:
                return None

            def look():
                return _reply_in_topic(event, bridge, reply_to, jobs.append)
        first, turn = lanes.setdefault(str(getattr(source, "thread_id", "")), (asyncio.Lock(), asyncio.Lock()))
        try:
            async with first:
                verdict = await asyncio.to_thread(look)
                for job in jobs:  # tasks start in this order, so they queue for `turn` in it
                    task = asyncio.create_task(_in_background(turn, job))
                    background.add(task)
                    task.add_done_callback(background.discard)
            return verdict
        except Exception as exc:  # Hermes hands a message to the model when a hook raises
            log("bridge_hook_error", error_type=type(exc).__name__)
            if getattr(source, "thread_id", None) or getattr(event, "reply_to_message_id", None):
                return SKIP
            return None

    return {"pre_tool_call": pre_tool_call, "post_approval_response": post_approval_response,
            "pre_gateway_dispatch": pre_gateway_dispatch}
