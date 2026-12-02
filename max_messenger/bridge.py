"""The plugin side of the bridge: its settings, and handing them with the bot token to the sidecar.

The sidecar keeps the token in memory only, so after a sidecar restart it waits for the plugin.
`Sync.kick()` hands the settings over at most every `EVERY` seconds: from the dispatch hook (any
gateway message) and from every `max_*` tool. It does the socket call in a thread: neither the
message nor the tool waits for it. The hourly idle task calls `Sync.run()` too (Hermes runs idle
tasks first about an hour after the gateway starts, so it is the fallback, not the main way).
The token is read from Hermes secrets in the gateway and goes only to the sidecar socket.

Voice summaries (`bridge.voice_summary`): the sidecar runs `hermes max-messenger voice-summary` for a
long voice message, so it gets the path of `hermes` and the Hermes home of this gateway with the
settings: the short process then uses this profile's speech-to-text, model and keys.

Photos and files (`bridge.media`, 0.6.0): off unless the owner turns them on, since then files of other
people land in the cloud of Telegram (in the group layout, before every member). The sidecar gets the
size limit in bytes.
"""
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

from . import client, gate

EVERY = 600.0
CALL_TIMEOUT = 2.0
VOICE_MIN_SECONDS = 60
MEDIA_MB, MEDIA_MAX_MB = 20, 50  # a bot uploads files up to 50 MB
TOKEN_NAME = "TELEGRAM_BOT_TOKEN"
logger = logging.getLogger("max_messenger.bridge")


def number(value):
    """A Telegram or MAX id from the settings: an integer, or its digits (with a minus) as a string."""
    if type(value) is int:  # noqa: E721 - bool is not an id
        return value
    if isinstance(value, str):
        digits = value.strip()
        body = digits[1:] if digits.startswith("-") else digits
        if body.isascii() and body.isdigit() and len(body) <= 20:
            return int(digits)
    return None


def voice_settings(node) -> dict:
    """`bridge.voice_summary`: None unless `enabled` is a real true."""
    node = node if isinstance(node, dict) else {}
    if node.get("enabled") is not True:
        return None
    minimum = node.get("min_seconds")
    hermes = node.get("hermes")
    return {"min_seconds": minimum if type(minimum) is int and minimum > 0 else VOICE_MIN_SECONDS,  # noqa: E721
            "hermes": hermes.strip() if isinstance(hermes, str) and hermes.strip() else None}


def media_settings(node) -> dict:
    """`bridge.media`: None unless `enabled` is a real true; `max_mb` a whole number from 1 to 50, else 20."""
    node = node if isinstance(node, dict) else {}
    if node.get("enabled") is not True:
        return None
    size = node.get("max_mb")
    return {"max_mb": size if type(size) is int and 0 < size <= MEDIA_MAX_MB else MEDIA_MB}  # noqa: E721


def find_hermes(override=None):
    """The `hermes` to run: the owner's path (it must be a file), else PATH, else the installer's place."""
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else None
    found = shutil.which("hermes")
    if found:
        return str(Path(found).absolute())
    fallback = Path.home() / ".local" / "bin" / "hermes"
    return str(fallback) if fallback.is_file() else None


def hermes_home():
    try:
        from hermes_constants import get_hermes_home
    except ImportError:  # outside Hermes
        return None
    return str(get_hermes_home())


def settings(get_config) -> dict:
    """The bridge settings as the hook and the sidecar use them; `enabled` is False unless they hold."""
    node = get_config("bridge", default={})
    node = node if isinstance(node, dict) else {}
    chat_id = number(node.get("chat_id"))
    raw_thread = node.get("thread_id")
    thread_id = None if raw_thread in (None, "") else number(raw_thread)
    groups = sorted({g for g in (number(x) for x in gate.ids(node.get("group_ids", []))) if g is not None})
    enabled = (node.get("enabled") is True and chat_id is not None
               and (raw_thread in (None, "") or thread_id is not None))
    allowed = gate.ids(node.get("allowed_user_ids", []))
    # a positive chat is a direct chat with the bot: one topic per MAX chat (0.5.0); a negative one is a
    # group with one bridge topic (0.4)
    layout = "dm" if chat_id is not None and chat_id > 0 else "topic"
    return {"enabled": enabled, "chat_id": chat_id, "thread_id": None if layout == "dm" else thread_id,
            "layout": layout, "group_ids": groups,
            "allowed_user_ids": allowed,
            # who may hide and show senders (`!скрыть`): these, and everyone who may write to MAX
            "moderator_ids": allowed | gate.ids(node.get("moderator_ids", [])),
            "contact_phone": node.get("contact_phone") is True,
            "voice_summary": voice_settings(node.get("voice_summary")),
            "media": media_settings(node.get("media"))}


def hermes_secret(name):
    try:
        from agent.secret_scope import get_secret
    except ImportError:  # outside Hermes
        return None
    return get_secret(name)


def _thread(fn):
    threading.Thread(target=fn, name="max-bridge-sync", daemon=True).start()


class Sync:
    def __init__(self, get_data_dir: Callable, get_config: Callable, *, get_secret=hermes_secret,
                 call=client.call, clock=time.monotonic, spawn=None, log=lambda *a, **k: None,
                 find_hermes=find_hermes, get_home=hermes_home):
        self._get_data_dir, self._get_config = get_data_dir, get_config
        self._get_secret, self._call = get_secret, call
        self._find_hermes, self._get_home = find_hermes, get_home
        self._clock, self._spawn, self._log = clock, spawn or _thread, log
        self._last = None
        self._lock = threading.Lock()

    def _request(self):
        """(args, outcome code): what to send to the sidecar, or None and why not."""
        s = settings(self._get_config)
        if not s["enabled"]:
            return {"enabled": False}, None
        token = self._get_secret(TOKEN_NAME)
        if not isinstance(token, str) or not token.strip():
            return None, "token_missing"
        args = {"enabled": True, "chat_id": s["chat_id"], "thread_id": s["thread_id"],
                "group_ids": s["group_ids"], "contact_phone": s["contact_phone"], "token": token.strip()}
        if s["layout"] == "dm":
            del args["thread_id"]
        if s["media"]:
            args["media"] = {"max_bytes": s["media"]["max_mb"] * 1024 * 1024}
        voice = s["voice_summary"]
        if voice:
            hermes, home = self._find_hermes(voice["hermes"]), self._get_home()
            if hermes and home:
                args["voice_summary"] = {"min_seconds": voice["min_seconds"], "hermes": hermes, "hermes_home": home}
            else:
                self._log("voice_summary", status="hermes_not_found")
        return args, None

    def _send(self, args) -> str:
        # a direct chat (0.5.0) goes by its own operation: a sidecar of 0.4 does not know it and so never
        # posts into a direct chat; it is told `enabled: false` by the old one
        dm = args["enabled"] and settings(self._get_config)["layout"] == "dm"
        answer = self._call(self._get_data_dir(), "bridge_configure_dm" if dm else "bridge_configure", args,
                            CALL_TIMEOUT)
        status = answer.get("status") if isinstance(answer, dict) else None
        self._log("bridge_sync", enabled=args["enabled"], status=status)
        return str(status)

    def run(self) -> str:
        """Hand the settings over now (the idle task). Never raises."""
        try:
            args, why = self._request()
            if args is None:
                self._log("bridge_sync", status=why)
                return why
            return self._send(args)
        except Exception as exc:
            logger.warning("max-messenger bridge sync failed: %s", type(exc).__name__)
            return "error"

    def kick(self, force=False):
        """From a hook or a tool: at most every `EVERY` seconds (`force`: now, for a sidecar that
        said it has no settings), in a thread. Never raises."""
        try:
            with self._lock:
                now = self._clock()
                if not force and self._last is not None and now - self._last < EVERY:
                    return
                self._last = now
            args, why = self._request()  # the secret scope is the caller's: read it here
            if args is None:
                self._log("bridge_sync", status=why)
                return

            def send():
                try:
                    self._send(args)
                except Exception as exc:
                    logger.warning("max-messenger bridge sync failed: %s", type(exc).__name__)
            self._spawn(send)
        except Exception as exc:
            logger.warning("max-messenger bridge sync failed: %s", type(exc).__name__)
