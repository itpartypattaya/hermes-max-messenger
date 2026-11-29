# Changelog

## 0.2.0 (unreleased) — probe build for live checks
- Access gate for every max_* tool: Telegram, direct chat, an id from `gateway_actor_ids`, a bound
  session (read with `bound_session_env`, so stale process variables never count). Cron refused.
- Send path without sending: `max_send_draft` posts the exact text (limit 3000 UTF-16) and returns
  a draft id; the `pre_tool_call` hook asks a human with a key unique to that draft;
  `post_approval_response` records a real "yes"; `max_send_confirm` needs that evidence, uses it
  once, and reports `probe_confirmed` without sending to MAX. One pending draft per session, 10 min.
- Bridge hook: a reply in the configured topic to a known bridge message is taken (`skip`) and never
  reaches the model, also when the hook fails; everything else flows as usual.
- Probe journal `probe.log` in the data dir: ids and flags only, no texts.

## 0.1.0 (unreleased)
- Skeleton: manifest v2 with `python_runtime: external`, six tools, three hooks, the
  `hermes max-messenger` CLI and a bundled skill. Tools report `not_set_up`, `setup_stale` or
  `sidecar_down`; sending is blocked by the `pre_tool_call` hook and refused by the tools.
- Passes `hermes plugins validate` and `hermes plugins doctor --ci` on Hermes 0.23.4.
