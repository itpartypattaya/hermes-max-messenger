"""Access gate for the max_* tools: the context must be established positively, else refuse.

Values come from `gateway.session_context.bound_session_env`: it returns "" for anything this
turn did not bind, so stale `HERMES_SESSION_*` variables of the process never count as context.
"""
from typing import Callable, Optional

_NAMES = {
    "platform": "HERMES_SESSION_PLATFORM",
    "chat_type": "HERMES_SESSION_CHAT_TYPE",
    "actor_id": "HERMES_SESSION_ACTOR_ID",
    "session_key": "HERMES_SESSION_KEY",
    "cron": "HERMES_CRON_SESSION",
}


def session_facts() -> Optional[dict]:
    """What this turn bound, or None when Hermes offers no bound-context reader."""
    try:
        from gateway.session_context import bound_session_env
    except ImportError:
        return None
    return {key: bound_session_env(name) for key, name in _NAMES.items()}


def refusal(facts: Optional[dict], get_config: Callable) -> Optional[str]:
    """None when the max_* tools may run here; otherwise a short reason code."""
    if facts is None:
        return "no_session_context"
    if facts["cron"]:
        return "cron"
    if facts["platform"] != "telegram":
        return "surface_not_allowed"
    if get_config("gateway_dm_only", default=True) and facts["chat_type"] != "dm":
        return "not_dm"
    allowed = {str(x) for x in (get_config("gateway_actor_ids", default=[]) or [])}
    if not facts["actor_id"] or facts["actor_id"] not in allowed:
        return "actor_not_allowed"
    if not facts["session_key"]:
        return "no_session"
    return None
