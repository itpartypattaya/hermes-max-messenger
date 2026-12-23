"""Tool handlers. Every tool: the access gate first, then the setup check, then the sidecar, each
call within its own deadline (a hung sidecar must not hang the agent).

Sending is two tools and a human in between (forwarding, 0.8.0, too: `max_forward_draft` instead of
`max_send_draft`, the same `max_send_confirm`):
- `max_send_draft`: the sidecar prepares a draft (finds the chat, keeps the text), the handler posts
  the preview in this chat; a preview that is too long or did not arrive cancels the draft;
- `max_send_confirm`: the hook asks a human (see `hooks.py`); the handler sends only with that
  human's "yes" to this very draft, once.

`max_download` (0.7.0) is a read: the sidecar writes the attachment to a file and answers with its path. It
gets a longer deadline than the other reads: a 20 MB file takes longer than a page of history.
"""
import json
from pathlib import Path
from typing import Callable

from ..sidecar import download
from ..sidecar import send as sends
from ..sidecar import story as stories
from . import client, gate, notice, preview
from .bridge import hermes_secret
from .drafts import Drafts

CALL_TIMEOUT = 10.0  # the sidecar gives MAX 8 s per operation
DOWNLOAD_TIMEOUT = download.WORST + 5  # a download the sidecar finishes in its own limits is never "lost"
STORY_PREPARE_TIMEOUT = stories.PREPARE_WORST + 5  # ffmpeg makes the story picture (0.9.0)
STORY_SEND_TIMEOUT = stories.PUBLISH_TIMEOUT + 5   # the upload of the picture and the story
SEND_TIMEOUTS = {"forward": sends.FORWARD_WORST + 5, "story": STORY_SEND_TIMEOUT}  # by the kind of the draft
TIMEOUTS = {"download": DOWNLOAD_TIMEOUT, "prepare_story": STORY_PREPARE_TIMEOUT}
# tool → (sidecar operation, the arguments it may pass on)
READ_TOOLS = {
    "max_me": ("me", ()),
    "max_chats": ("chats", ("before_ms",)),
    "max_history": ("history", ("chat_id", "before_ms")),
    "max_download": ("download", ("chat_id", "message_id", "index")),
}
ENVELOPE = ("proto", "id")
SEND_LOST = ("The answer of the sidecar to this send was lost: the message may or may not have "
             "reached MAX. Do not send it again; check it with max_status (draft_id) or max_history.")


def _ok(result) -> bool:
    """`ctx.post_message` result counts as delivered only when it says so positively."""
    get = result.get if isinstance(result, dict) else (lambda k, d=None: getattr(result, k, d))
    return get("ok", False) is True and get("delivered", True) is not False


def _message_id(value):
    """A MAX message id from the model: an integer, or its digits as a string; else None."""
    if type(value) is int and value > 0:  # noqa: E721 - bool is not an id
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20:
        return int(value)
    return None


def make_handlers(get_data_dir: Callable[[], Path], get_config: Callable, *,
                  drafts: Drafts, post_message: Callable[[str], object],
                  facts: Callable[[], dict] = gate.session_facts,
                  log: Callable[..., None] = lambda *a, **k: None,
                  call: Callable = client.call, sync=None, post_photo: Callable = None) -> dict:
    """Handlers keyed by tool name. `get_data_dir` resolves the per-profile data dir on each call.
    `post_photo(facts, path, caption) -> bool` shows the story picture in the chat of the turn (0.9.0)."""
    if post_photo is None:
        def post_photo(current, path, caption, digest=None):
            return notice.send_photo(hermes_secret(notice.TOKEN_NAME), current.get("chat_id"),
                                     current.get("thread_id"), path, caption, digest=digest)

    def ask_sidecar(op: str, args: dict, timeout=None) -> dict:
        if sync is not None:
            sync.kick()  # the bridge settings, in a thread: the tool does not wait for it
        try:
            data_dir = get_data_dir()
        except FileNotFoundError:
            # plugin_data_dir() raises it when the bound profile was deleted or renamed.
            return {"status": "profile_unavailable",
                    "hint": "The Hermes profile of this session no longer exists."}
        setup = client.setup_state(data_dir)
        if setup["status"] != "ok":
            return setup
        resp = call(data_dir, op, args, timeout if timeout is not None else TIMEOUTS.get(op, CALL_TIMEOUT))
        return {k: v for k, v in resp.items() if k not in ENVELOPE}

    def refused(tool: str):
        current = facts()
        reason = gate.refusal(current, get_config,
                              sending=tool in ("max_send_draft", "max_forward_draft", "max_story_draft",
                                               "max_send_confirm"))
        if reason:
            log("gate_refused", tool=tool, reason=reason, platform=(current or {}).get("platform"),
                chat_type=(current or {}).get("chat_type"), source=(current or {}).get("source"))
            return current, json.dumps({"status": "refused", "reason": reason})
        return current, None

    def sending_off():
        if gate.switch(get_config, "send_enabled"):
            return None
        return json.dumps({"status": "send_disabled",
                           "hint": "Sending is off (`send_enabled: false` in plugin settings)."})

    def stories_off():
        if gate.switch(get_config, "stories_enabled"):
            return None
        return json.dumps({"status": "stories_disabled",
                           "hint": "Stories are off (`stories_enabled: false` in plugin settings)."})

    def read_tool_for(name):
        op, allowed = READ_TOOLS[name]

        def read_tool(args: dict, **kwargs) -> str:
            _, refusal = refused(name)
            if refusal:
                return refusal
            passed = {k: args[k] for k in allowed if isinstance(args, dict) and k in args}
            return json.dumps(ask_sidecar(op, passed), ensure_ascii=False)
        return read_tool

    def status(args: dict, **kwargs) -> str:
        _, refusal = refused("max_status")
        if refusal:
            return refusal
        if isinstance(args, dict) and args.get("draft_id") is not None:
            return json.dumps(ask_sidecar("outcome", {"draft_id": args["draft_id"]}), ensure_ascii=False)
        return json.dumps(ask_sidecar("status", {}), ensure_ascii=False)

    def show(session_key, draft_id, shown):
        """Post the preview of a draft; a preview too long or not delivered cancels the draft (an answer)."""
        def cancel(reason):
            ask_sidecar("cancel", {"session_key": session_key, "draft_id": draft_id, "reason": reason})

        if preview.utf16_len(shown) > preview.LIMIT_UTF16:
            cancel("too_long")
            return json.dumps({"status": "too_long", "hint": "Split the message into shorter parts."})
        delivered = _ok(post_message(shown))
        log("preview_posted", draft=draft_id[:6], delivered=delivered, preview_utf16=preview.utf16_len(shown))
        if not delivered:
            cancel("preview_failed")
            return json.dumps({"status": "preview_failed",
                               "hint": "The preview did not reach the chat, so there is nothing to confirm."})
        return None

    def ready(draft_id, prepared):
        out = {"status": "draft_ready", "draft_id": draft_id,
               "next": "Call max_send_confirm with this draft_id; a human confirms it there."}
        if prepared.get("warning"):
            out["warning"] = prepared["warning"]
        return json.dumps(out)

    def send_draft(args: dict, **kwargs) -> str:
        current, refusal = refused("max_send_draft")
        if refusal:
            return refusal
        off = sending_off()
        if off:
            return off
        args = args if isinstance(args, dict) else {}
        chat_id, text, reply_raw = args.get("chat_id"), args.get("text"), args.get("reply_to")
        reply_to = _message_id(reply_raw)
        if (type(chat_id) is not int or not isinstance(text, str) or not text.strip()  # noqa: E721
                or (reply_raw is not None and reply_to is None)):
            return json.dumps({"status": "invalid_arguments",
                               "hint": "Need an integer chat_id, non-empty text, and reply_to (optional) "
                                       "as a message id from max_history."})
        if preview.utf16_len(text) > preview.LIMIT_UTF16:
            return json.dumps({"status": "too_long", "hint": "Split the message into shorter parts."})
        session_key = current["session_key"]
        request = {"session_key": session_key, "chat_id": chat_id, "text": text}
        if reply_to is not None:
            request["reply_to"] = reply_to
        drafts.drop_session(session_key)  # the sidecar replaces them too, whatever comes next
        prepared = ask_sidecar("prepare", request)
        if prepared.get("status") != "draft_ready":
            return json.dumps(prepared, ensure_ascii=False)
        draft_id = prepared["draft_id"]
        failed = show(session_key, draft_id, preview.preview(prepared, text))
        if failed:
            return failed
        drafts.create(session_key, draft_id, chat_id, prepared["chat"].get("title"), len(text))
        return ready(draft_id, prepared)

    def forward_draft(args: dict, **kwargs) -> str:
        current, refusal = refused("max_forward_draft")
        if refusal:
            return refusal
        off = sending_off()
        if off:
            return off
        args = args if isinstance(args, dict) else {}
        chat_id, source_chat_id = args.get("chat_id"), args.get("from_chat_id")
        message_id = _message_id(args.get("message_id"))
        if type(chat_id) is not int or type(source_chat_id) is not int or message_id is None:  # noqa: E721
            return json.dumps({"status": "invalid_arguments",
                               "hint": "Need integers chat_id (where to, from max_chats), from_chat_id and "
                                       "message_id (the message, from max_history)."})
        session_key = current["session_key"]
        drafts.drop_session(session_key)  # the sidecar replaces them too, whatever comes next
        prepared = ask_sidecar("prepare_forward", {"session_key": session_key, "chat_id": chat_id,
                                                   "from_chat_id": source_chat_id, "message_id": message_id})
        if prepared.get("status") != "draft_ready":
            return json.dumps(prepared, ensure_ascii=False)
        draft_id = prepared["draft_id"]
        failed = show(session_key, draft_id, preview.forward_preview(prepared))
        if failed:
            return failed
        drafts.create(session_key, draft_id, chat_id, prepared["chat"].get("title"), 0, kind="forward")
        return ready(draft_id, prepared)

    def story_draft(args: dict, **kwargs) -> str:
        current, refusal = refused("max_story_draft")
        if refusal:
            return refusal
        off = sending_off() or stories_off()
        if off:
            return off
        if current.get("chat_type") != "dm":  # the picture is shown before any yes: never to a group
            return json.dumps({"status": "refused", "reason": "stories_dm_only"})
        args = args if isinstance(args, dict) else {}
        image_path, link = args.get("image_path"), args.get("link")
        if not isinstance(image_path, str) or not image_path or (link is not None and not isinstance(link, str)):
            return json.dumps({"status": "invalid_arguments",
                               "hint": "Need image_path (a local picture file) and, optionally, link (https://...)."})
        session_key = current["session_key"]
        drafts.drop_session(session_key)
        request = {"session_key": session_key, "image_path": image_path}
        if link is not None:
            request["link"] = link
        prepared = ask_sidecar("prepare_story", request)
        if prepared.get("status") != "draft_ready":
            return json.dumps(prepared, ensure_ascii=False)
        draft_id = prepared["draft_id"]
        caption = preview.story_caption(prepared)
        if len(caption) > notice.CAPTION_LIMIT:
            ask_sidecar("cancel", {"session_key": session_key, "draft_id": draft_id, "reason": "too_long"})
            return json.dumps({"status": "too_long", "hint": "The link is too long to show with the picture. "
                                                             "Use a shorter link."})
        delivered = post_photo(current, prepared["image"], caption, digest=prepared.get("digest")) is True
        log("preview_posted", draft=draft_id[:6], delivered=delivered, kind="story")
        if not delivered:
            ask_sidecar("cancel", {"session_key": session_key, "draft_id": draft_id, "reason": "preview_failed"})
            return json.dumps({"status": "preview_failed",
                               "hint": "The story picture did not reach the chat, so there is nothing to confirm."})
        site = (prepared.get("link") or {}).get("host_shown") or "без ссылки"
        drafts.create(session_key, draft_id, current.get("actor_id"), site, 0, kind="story")
        return json.dumps({"status": "draft_ready", "draft_id": draft_id,
                           "next": "Call max_send_confirm with this draft_id; a human confirms it there."})

    def send_confirm(args: dict, **kwargs) -> str:
        current, refusal = refused("max_send_confirm")
        if refusal:
            return refusal
        off = sending_off()
        if off:
            return off
        draft_id = args.get("draft_id") if isinstance(args, dict) else None
        draft = drafts.consume_approved(draft_id, current["session_key"]) if isinstance(draft_id, str) else None
        log("confirm_handler", draft=str(draft_id)[:6], evidence=draft is not None)
        if draft is None:
            return json.dumps({"status": "not_confirmed",
                               "hint": "No human confirmation for this draft. Create a new draft."})
        if draft.kind == "story":
            off = stories_off()
            if off:
                return off
        result = ask_sidecar("send", {"session_key": current["session_key"], "draft_id": draft_id},
                             SEND_TIMEOUTS.get(draft.kind))
        if result.get("status") in ("sidecar_timeout", "sidecar_lost"):
            result["hint"] = SEND_LOST
        log("send_result", draft=draft_id[:6], status=result.get("status"))
        return json.dumps(result, ensure_ascii=False)

    handlers = {name: read_tool_for(name) for name in READ_TOOLS}
    handlers["max_status"] = status  # the sidecar `status`, or `outcome` of one draft
    handlers["max_send_draft"] = send_draft
    handlers["max_forward_draft"] = forward_draft
    handlers["max_story_draft"] = story_draft
    handlers["max_send_confirm"] = send_confirm
    return handlers
