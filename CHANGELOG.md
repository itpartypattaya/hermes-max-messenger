# Changelog

## 0.3.0 (unreleased) — the sidecar
- Sidecar process with its own venv: `hermes max-messenger setup` installs PyMax 2.5.0 from PyPI by
  the hashes of `sidecar/requirements.lock` (wheels only); one sidecar per profile under `flock`,
  unix socket `0600`, restore-only connection, journal of sends, logs without texts or tokens.
- CLI: `setup`, `login` (QR), `logout`, `start`, `stop`, `status`, `reconnect`; an example systemd
  user unit in `contrib/`.
- Reading: `max_me`, `max_chats`, `max_history` (about 48 KB per call, cursor), `max_status`.
- Sending: `max_send_draft` → preview → `max_send_confirm` → human yes → one send → read back
  (`sent_verified` / `sent_unverified` / `unknown`); off until `send_enabled: true`.
- Access gate for local sessions (`allow_local_sessions`, reading only), kanban, mistyped settings.
- Bridge: incoming MAX messages into one Telegram topic (direct chats and `bridge.group_ids`, at most
  20 a minute, a note after downtime); a reply there by `bridge.allowed_user_ids` goes back to MAX
  without the model, the outcome shown on the reply.
- README in English and Russian with disclosure, threat model and how to revoke access.
- CI: setup from the lock on Linux and macOS with Python 3.11 and 3.14, a wrong hash refused, the
  lock reproducible, no data of the pilot install in the tree.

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
