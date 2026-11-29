"""Hooks. Every one returns fast and does no I/O: a slow or failing hook blocks the agent's tools.

0.1.0 has no approval evidence and no bridge yet, so:
- `pre_tool_call` blocks `max_send_confirm` outright (fail closed) and ignores every other tool;
- `post_approval_response` records nothing;
- `pre_gateway_dispatch` lets every message through to Hermes as usual.
"""


def pre_tool_call(tool_name="", args=None, task_id="", **kwargs):
    if tool_name != "max_send_confirm":
        return None
    return {"action": "block", "message": "MAX: sending is not available in this version of max-messenger."}


def post_approval_response(**kwargs):
    return None


def pre_gateway_dispatch(event=None, gateway=None, session_store=None, **kwargs):
    return None
