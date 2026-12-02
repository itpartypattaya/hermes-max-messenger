"""Access gate for the max_* tools: the context must be established positively, else refuse.

Values come from `gateway.session_context.bound_session_env`: it returns "" for anything this
turn did not bind, so stale `HERMES_SESSION_*` variables of the process never count as context.

A local session (CLI, TUI, Desktop, ACP) binds no messaging platform; its client is the creation
label in the turn's frozen policy (`gateway.session_policy.active_policy().source`). Kanban workers,
`hermes -z`, cron and third-party integrations run as local sessions too, so only the labels of the
four interactive clients count as local; everything else is refused.
"""
from typing import Callable, Optional

_NAMES = {
    "platform": "HERMES_SESSION_PLATFORM",
    "chat_type": "HERMES_SESSION_CHAT_TYPE",
    "actor_id": "HERMES_SESSION_ACTOR_ID",
    "session_key": "HERMES_SESSION_KEY",
    "chat_id": "HERMES_SESSION_CHAT_ID",      # where a story preview picture goes (0.9.0)
    "thread_id": "HERMES_SESSION_THREAD_ID",
    "cron": "HERMES_CRON_SESSION",
}
# Creation labels of interactive local clients (`gui` is Desktop), as `gateway.session_policy.SURFACES`.
LOCAL_CLIENTS = frozenset({"cli", "tui", "gui", "acp"})


def switch(get_config: Callable, key: str) -> bool:
    """A setting that widens access: on only when it is the boolean `true`. Hermes passes a value
    that breaks `config_schema` through with a log warning, so "false" must not read as on."""
    return get_config(key, default=False) is True


def ids(value) -> set:
    """A list of user ids from the settings; one id written without a list counts as that one.
    Anything of another shape (a dict, a bool, a float, nested lists) lets nobody in."""
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in items):
        return set()
    return {str(x).strip() for x in items} - {""}


def _local_source() -> str:
    try:
        from gateway.session_policy import active_policy
    except ImportError:
        return ""
    policy = active_policy()
    return str(getattr(policy, "source", "") or "") if policy is not None else ""


def session_facts() -> Optional[dict]:
    """What this turn bound, or None when Hermes offers no bound-context reader."""
    try:
        from gateway.session_context import bound_session_env
    except ImportError:
        return None
    facts = {key: bound_session_env(name) for key, name in _NAMES.items()}
    facts["source"] = _local_source()
    return facts


def refusal(facts: Optional[dict], get_config: Callable, *, sending: bool = False) -> Optional[str]:
    """None when the max_* tools may run here; otherwise a short reason code.

    `sending`: the call drafts or confirms a send (Telegram only in v1)."""
    if facts is None:
        return "no_session_context"
    if facts["cron"]:
        return "cron"
    if facts["platform"] == "telegram":
        if get_config("gateway_dm_only", default=True) is not False and facts["chat_type"] != "dm":
            return "not_dm"
        if not facts["actor_id"] or facts["actor_id"] not in ids(get_config("gateway_actor_ids", default=[])):
            return "actor_not_allowed"
        if not facts["session_key"]:
            return "no_session"
        return None
    source = facts["source"]
    if facts["platform"] or source not in LOCAL_CLIENTS:
        return "kanban" if source == "kanban" else "surface_not_allowed"
    if sending:
        return "send_unsupported_surface"
    if not switch(get_config, "allow_local_sessions"):
        return "local_not_allowed"
    return None
