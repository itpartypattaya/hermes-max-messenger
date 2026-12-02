# Changelog

## 0.5.2 (unreleased) — a pinned card of the person in each dialog topic
- Direct-chat layout: right after the first post of a dialog topic the bridge posts a card and pins it
  without a notification: `📇` the person's full names (first and last name; a second, different name
  of the profile as «также: …»), `📞` the phone number when `contact_phone` is on (or «MAX не показывает
  номер» when MAX does not give it), `🔗` the profile link when MAX gives one (it carries the nickname).
  Groups get no card. While MAX does not answer about the person the card waits (never posted half
  empty) and comes with a later post. A card Telegram does not pin stays unpinned (logged, no retry).
- Topics opened by 0.5.0 get their card once, after the next settings (`topics.card_message_id`, a new
  column added on open). The log has no names and no numbers.

## 0.5.1 (unreleased) — summaries of long voice messages
- Bridge, both layouts: with `bridge.voice_summary.enabled: true`, a voice message of `min_seconds` (60) or more
  gets two lines in its caption once posted: `🤖 О чём: …` and `👉 Итог: …`. The sidecar runs
  `hermes max-messenger voice-summary` (new command) for it: Hermes speech-to-text, then the model of
  the plugin's own slot `auxiliary.max_voice_summary` (new; unset: the main model). One voice message
  at a time, at most 5 waiting, a folder of its own that is also its `TMPDIR`, deleted after every
  outcome and on start; `HERMES_HOME` of the gateway, so the profile's own keys are used. Any failure
  leaves the caption; Telegram's 429 gets one more try. The transcript stays in that process's memory.
- The plugin calls `tools.transcription_tools.transcribe_audio`, which is not public Hermes API
  (`hermes plugins validate` warns); if it moves, the answer is `stt_unavailable`.
- Checked live on Hermes 0.23.4 (02.12.2026, synthetic 80 s voice): whisper-1, `openai-codex`
  `gpt-5.6-terra` and the main model; 13–17 s and 213 MB a run; no trace of the text left on disk.

## 0.5.0 (unreleased) — the bridge in a direct chat with the bot, one topic per MAX chat
- A positive `bridge.chat_id` puts the bridge in that person's direct chat with the bot (Threaded
  Mode): one topic per MAX chat, opened for the dialogs of the last 14 days when it is turned on (first
  post only, no archive) and for new chats with their first message. Every post of a chat goes to its
  topic; nothing goes to the chat without a topic. The group layout of 0.4 is unchanged.
- Anything the person writes in a topic goes to that MAX chat (`bridge_say`): text, photo, file, video,
  voice (as voice, with its length), forwards with a "Переслано от" line. Stickers, round videos, GIFs,
  contacts, locations, polls, albums, glued messages, quotes of another chat and "!"/"/" lines do not.
  A file is fetched with `getFile` (20 MB) and uploaded by PyMax inside the send; a send is checked
  only when MAX has the attachment.
- The hook keeps every bridge topic (also one the bridge replaced) and every reply quoting MAX from
  the model, whatever `enabled` says, and every topic of the chat when `bridge.db` cannot be read.
- `topics` in `bridge.db` (rows never dropped, a replaced topic kept with `current = 0`) is a contract
  for an install's own guard plugin (README).
- A topic Telegram refuses is made again once; a chat whose topic cannot be made waits 10 minutes
  without holding others (`deferred` in the state); three in a row stop the bridge.
- New sidecar operations `bridge_configure_dm` and `bridge_say`; `bridge_configure` refuses a direct
  chat, so no pair of 0.4 and 0.5 posts into a direct chat. Outcomes and command answers go to the
  topic they belong to (the journal keeps `thread_id`).

## 0.4.1 (unreleased) — what goes to MAX is the person's own reply
Found by a review (Codex gpt-6.2-astra) and checked on the Telegram adapter of Hermes 0.23.4:
- A text reply to a bridge voice post was refused as media: the adapter caches the replied-to voice into
  `media_urls`, retypes the event and adds a note with a file path to its text. The hook now takes the
  text and the media of the reply itself (`event.raw_message`), so such a reply goes to MAX as typed.
- Text messages sent within 1.5 s are glued by the adapter into one event (the first one's reply
  target): two replies to two people could go to the first. A glued event now sends nothing and the
  person is asked to send replies one by one.
- A message with any line starting with "!" never goes to MAX (was: only the first line).

## 0.4.0 (unreleased) — voice, contacts, hiding senders
- Bridge: a MAX voice message comes into the topic as a Telegram voice message (`sendVoice`, OGG/Opus
  from MAX, caption with who and how long). The file is fetched (https only, no redirects, 10 MB at
  most, in memory) right before its post, never for a summary; any trouble with it posts the text
  version instead, so one file never stops the bridge.
- Bridge: a shared contact shows its name; its phone number only with `bridge.contact_phone: true`.
- Bridge: `!скрыть` / `!блок` / `!вернуть` as a reply to a post hides a MAX sender from the topic or
  shows them again (live, from the queue, after a gap, in summaries); MAX is not touched. One command
  per Telegram message. New `bridge.moderator_ids`: may command, may not write to MAX.
- A reply starting with "!" never goes to MAX (hook and sidecar both refuse it).
- Every post of the bot in the topic is remembered (`bridge.db`: `posts`), so replies to notes,
  summaries and answers never reach the model. `bridge.db` of 0.3.0 is migrated on open.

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
