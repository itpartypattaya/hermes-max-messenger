# Changelog

## 0.11.1 (2027-01-01) — clearer refusals, logs that do not grow for ever, CI that runs every test
- Direct chat, no `bridge.db` or no `topics` in it (the sidecar never ran on this machine): the bot said "try again in
  a minute", which never helped. Now it names the commands that start the sidecar and, with the bridge off, the other
  way out: `bridge.chat_id` taken out of the settings. Such a message still never reaches the model.
- After the MAX connection dropped, the tools answered `{"ok": false, "status": "ready"}` for up to 10 s, while the old
  connection was closing. Now it is `reconnecting` at once; a refused draft or send says that nothing was sent.
- `probe.log` and the `sidecar.log` of `start` no longer grow without end: past 5 MB a log becomes `<name>.1` (in place of
  the one before it) and a new one begins. `sidecar.log` is checked at `start` only. The journal of sends is not cut.
- CI runs the whole suite a second time with the pinned PyMax and aiohttp and a real ffmpeg, and fails when a test is
  skipped there: 17 tests, among them those of what the plugin changes inside PyMax, were skipped on every machine.

## 0.11.0 (2026-12-24) — no messages lost after a gap, a bridge that reconnects by itself
Bridge, messages that could land where they should not:
- `chat_id` of the bridge changed while messages waited: they went to the new chat, and a post on its way could
  leave a link there. What waits (and an answer naming a person) is now dropped, the post on its way is
  stopped. Another topic of the same group still gets what waited.
- `!вернуть` brought back what the person wrote while hidden, when the bridge had not seen it yet (a gap in the
  MAX connection) or had it waiting in a stopped queue. The time of `!вернуть` is kept (`shown_at:<MAX user>` in
  `state` of `bridge.db`), older messages stay in MAX.
- `!скрыть` during the download of a voice message, photo or file, or while the topic of a new chat is being
  opened, now holds for that message too.
- A message deleted in MAX while the bridge was still asking MAX for its chat or its sender's name was posted and
  stayed; now it is never posted. An edit in the same moment is no longer lost.
- A voice message deleted in MAX whose post Telegram refused to delete: the summary, ready later, put the sender
  and the text back over "🗑 Удалено в MAX". Now it is dropped.

The bridge hook no longer holds up Hermes:
- While the sidecar hung, every message in a bridge topic stopped the whole gateway for up to 2 s (other chats
  and tools too), a locked `bridge.db` for half a second or more. `pre_gateway_dispatch` is now async: the
  database is read in a worker thread, and the sidecar gets the message in the background, after the hook has
  answered. The person hears the same as before. Messages of one topic keep their order, one topic does not
  wait for another.
- The hook does not wait for the sidecar on purpose: while it runs, Hermes holds the session of the topic busy, and
  a `/skill` command typed into a busy session goes to the model past the hook.
- In a group, a request to the sidecar that failed with an error left the person without a word; now they read that
  the message was not sent.
- The hand-over of the settings (every ten minutes) reads the token in its thread, in the scope of the caller.

Also:
- Nothing written in Telegram went to MAX with a real Telegram message: python-telegram-bot gives `photo=()` when
  there is no photo, and the hook took it for one (`not_text` in a group, "not sent" in a direct chat).
- A person in `moderator_ids` only can use `!скрыть` and `!вернуть` in the direct-chat layout too (they were
  silently ignored); still nothing of theirs goes to MAX.
- Turning on a direct chat: when MAX gave only a part of the chat list, the rest is read with the next settings,
  not forgotten.
- `hermes max-messenger stop` says "stopped" only when the sidecar let go of its lock, so `login`, `logout` or
  `start` right after it no longer answer `sidecar_running`.

Bridge, messages that did not come or came twice (independent reviews of 0.10.1):
- A message that came while MAX was away was lost for good when a newer one of the same chat got ahead of it: MAX
  did not give the history or the list of chats once, a live message arrived during the catch-up, or a live
  message could not be prepared. How far a chat is read is now kept apart (`read_to` in `bridge.db`) and moves only
  once its history was read with nothing left to post; what MAX did not give is asked for again after 30 s, then
  less and less often. Such messages may come after newer ones. A `bridge.db` of 0.10.1 starts from the newest
  handled message of each chat, so nothing old comes.
- 90 days after they were posted, old messages of a quiet chat came again as new. Nothing older is posted now.
- MAX away for more than about three minutes left the bridge standing without a word until somebody ran
  `reconnect`. Now, after the quick attempts, the sidecar tries every 10 minutes for as long as it takes
  (`auth_required` still stops it), and the bridge says once in Telegram that MAX is away or wants a new sign-in,
  with the commands. Answers in a topic no longer promise "later" when waiting does not help.
- A voice message Telegram took without answering in time was posted again as text.
- A bridge turned on for the first time before MAX was connected opened no topics until later settings.

Bridge, what goes to MAX:
- A file Hermes itself could not download went to MAX with the note of Hermes for the model ("The user attempted to
  send…") as its caption. Now only the person's own words go.
- A message with a link behind a word was refused as "several messages". It goes, with the address after the word.
- Signs of markup were lost on the way ("5*6*7" came as "567") under a 👍: PyMax 2.5.0 takes every text as
  markdown. What a person writes in the bridge now goes character for character.
- Group layout: with the bridge switched off, a reply to one of its posts went to the model with the quoted MAX
  text. When the sidecar did not answer in time the bot said "not sent", now "unknown", as in a direct chat.

Commands and tools:
- After MAX ended the session, `stop → login → start` did not work: `login` does not replace a saved session. All
  hints now say `stop → logout → login → start`.
- An update of the plugin that changes the lock file is noticed: `setup` keeps the sum of the lock file, and
  `setup_stale` asks to run it again. A venv made before keeps working, with a hint in `status`. A sidecar left in
  the old version is `sidecar_incompatible`, not `unknown_op`. README has a section on updating.
- `setup` does not touch the venv while a stopping sidecar still holds its lock.
- A second `start` exits like the first: 0 only when MAX is connected.
- The tool waits for a forward longer than its two steps in the sidecar may take (21 s, was 10 of 16).
- The time in the preview of a forward has its UTC offset.
- Docs: two tools missing in the skill's list, the one file of the data directory the agent may read, edits in
  Telegram that do not reach MAX, how long story pictures stay.

## 0.10.1 (2026-12-04) — speech-to-text at its new address in Hermes 0.23.6
- Hermes 0.23.6 moved speech-to-text from `tools.transcription_tools` to
  `speech.transcription.transcriber` (same `transcribe_audio`). The voice summary now imports the new
  address first and the old one after it. Nothing was broken: 0.23.6 keeps the old name as an alias of the
  same module (`hermes_agent/compat/moves.py`, "Moved modules kept for pinned catalog plugins" in the
  Hermes plugin guide), and 0.10.0 gets its summaries there too. This only stops relying on the alias.
- Tests: a stand-in Hermes core with speech-to-text in the new place, in the old one, in both and in
  neither (no alias, as in a Hermes that drops it).

## 0.10.0 (2026-12-03) — edits and deletions from MAX
- An edit in MAX changes the bridge post in place: the head line, "✏️ изменено в MAX" under it, then the
  new text (`editMessageText`) or the new caption of a photo or file (`editMessageCaption`). A voice
  message is not changed (its caption holds the summary). A queued message is changed in the queue; one
  edited while its post is on its way is corrected right after.
- A deletion in MAX takes the post back: younger than 48 hours it is deleted (`deleteMessages`), older or
  refused it says "🗑 Удалено в MAX" (a photo, file or voice post keeps its attachment, only the caption
  changes). A queued message is never posted (also when deleted while the topic
  of a new chat is being opened); one deleted while its post is on its way is deleted right after. The
  link of the post is forgotten (`seen.tg_message_id` is cleared), so a later edit cannot bring it back.
- The catch-up after a gap skips messages with `status == REMOVED`.
- `seen` gets a column `post_kind` (`text`, `media`, `voice`): how the post really went, so an edit uses
  the right call. Rows of 0.9.1 have none: edits leave them as they are, a deletion tries a text, then a
  caption.
- The adapter hands edits and deletions to the bridge through one plain callback, `on_change`, called
  inside PyMax's dispatch, so the changes of one message are applied in the order MAX sent them; they
  wait in the same queue as the answers in topics. A deletion carries ids only, never the deleted text.
- A 429 of up to 10 s is waited out once; anything else leaves the post as it is, with a code in the log,
  and is not tried again. An edit keeps the post without a link preview, as it was posted. Changes made
  while the sidecar was down are not carried over to posts already in a topic.
  The observer of 0.9.1 stays.
- Not checked live: whether a `WebClient` session gets the other person's edits and deletions.

## 0.9.1 (2026-12-03) — the observer
- The sidecar now listens to edits, deletions and read marks of MAX (PyMax 2.5.0 `on_message_edit`,
  `on_message_delete`, `on_message_read`, and opcode 140, a deletion of a range, which PyMax does not
  dispatch) and does nothing with them but one line each in the sidecar log, with codes only: never a chat,
  message or user id, a time, a text or a name. `observe edit by=self|peer`; `observe delete
  by=self|peer|unknown ids=1|many ttl=yes|no`; `observe delete_range`; `observe read by=self|peer
  unread=yes|no mark=equals_send|after_last_send|before_last_send|no_send`, the mark against the account's
  own messages in that chat (the last five since the sidecar started), and for the account's own mark
  `soon=yes|no`: within 10 s of its last message there.
- Why: mirroring edits and deletions in the topic and a read mark on a reply are planned, but whether these
  events reach a `WebClient` session at all, and what a read mark means, was never seen live. A few days of
  these lines decide it before any code is written for them.
- A deleted message that PyMax hands over with its text never leaves the adapter: only who sent it, how
  many ids and the `ttl` flag do (a test with PyMax's own models, run in the sidecar's venv).

## 0.9.0 (2026-12-03) — stories by button
- New tool `max_story_draft {image_path, link?}`: a story of the account, in the two steps of a send.
  The picture (JPEG, PNG or WebP, at most 20 MB, read with a bounded read) is copied into
  `stories/` of the data dir and made a 1080×1920 story picture by ffmpeg: the whole picture over a
  blurred, darkened copy, kept above 1640 px (PyMax 2.5.0 draws the link button at 1675–1781 px). The
  result is read-only and its sha256 is in the draft.
- The preview is the picture itself: the plugin sends it with `sendPhoto` of the Bot API to the chat
  and topic of the turn, with the whole link, its site (a punycode host decoded and flagged) and
  "seen by the account's contacts, 48 hours"; a picture that did not arrive cancels the draft. The
  card says "опубликовать сторис" and the site.
- `max_send_confirm` publishes it once (`send_story`), after checking the file against its sum (a
  picture changed after the preview is not published), and reads it back (`get_stories_by_id`): the
  story must carry exactly that link, else `sent_unverified`; `unknown` is never repeated.
- Links: https only, with a host, without a login, at most 500 characters. A new setting
  `stories_enabled` (off) on top of `send_enabled`; turning either off stops a pending story at the
  card. No ffmpeg: `ffmpeg_missing`. The tool waits up to 70 s for the picture and 35 s for the
  publish.
- After the Fable 5.2 review: a look-alike host typed in Unicode (`аpple.com`) is flagged like its
  `xn--` form; control, bidi, zero-width and space characters anywhere in the link, and a host of other
  than letters, digits, dots and dashes (`evil.com\hh.ru`) are refused; stories are drafted only in a
  direct chat (the picture is shown before any yes); the preview checks the picture against the frozen
  sum before showing it; a caption over Telegram's 1024 is `too_long` and shows nothing; after a publish
  of unknown outcome the next story warns; a changed picture is said as such, not as a refusal of MAX;
  the card keeps the end of a long site name; a layer without a link does not spoil the check;
  `stories/` is cleaned at sidecar start. Showing the picture waits up to 20 s more.
- Not in this version: video stories, removing a story by button.
- Not checked live yet: publishing on a real account (a public action: it needs the owner's yes), the
  shape of a story read back, who exactly sees it (`settings: 1`).

## 0.8.0 (2026-12-03) — `!удалить` in a topic and forwarding by button
- `!удалить` (direct-chat layout) as a reply in a topic to one's own message that went from that topic
  to MAX deletes it there for everyone. The MAX message comes from the journal of sends (only a reply
  of this topic that went: `sent_verified` / `sent_unverified`); it is read back first (the account's
  own, still there, at most 48 hours old), deleted (`delete_message`, `for_me=False`), and read back
  again: "deleted" only when MAX no longer has it (`status: REMOVED` or no message), else
  `delete_unverified`, and another `!удалить` may try again. The journal records `deleting` before MAX
  is asked; a restart turns it into `delete_unverified`. The same command delivered twice deletes
  once (`commands` in `bridge.db`). Only `allowed_user_ids`. Not in the group layout. The intro of a
  new topic and the hint name the command.
- New tool `max_forward_draft {chat_id, from_chat_id, message_id}`: a draft of forwarding one message
  to one chat; the preview says where from, by whom and when, the start of the text, the attachments,
  and where to; `max_send_confirm` (now "any MAX draft") asks for the yes, and the card says
  "переслать". One forward per draft (`forward_message`), checked by reading back: the account's
  message in the target chat with a FORWARD link to the very source chat and message, else
  `sent_unverified`; `unknown` is never repeated. The same gate and `send_enabled` as sending; a new
  draft of the session (a text or a forward) replaces the pending one.
- After the Codex and Fable 5.2 reviews: only a send whose read-back matched can be deleted; a
  deletion is taken on disk at once (a second `!удалить` finds it busy, a restart cannot lose it, and
  a restart says "check in MAX", not "not sent"); "deleted" only for `status: REMOVED`, an empty
  answer is "not found" and changes nothing; the bridge is checked again right before the deletion; a
  message still being sent gets "wait"; a lost answer of the sidecar says "check in MAX" instead of
  "repeat"; the sidecar itself requires the direct-chat layout and the topic. A forward reads the
  message again right before going and refuses it if it changed or was deleted after the preview
  (`source_changed`); a deleted message gives no draft. `max_status` no longer reads the bridge's
  records. The draft tools pass `warning` to the agent too. README states 0.8.0.
- A voice message from a topic is re-encoded before PyMax to Ogg Opus, mono, 48 kHz, 32 kbit/s: MAX
  refused Telegram's voice notes as they are and took exactly this form (PyMax #103, a live report on
  2.4.1; owner's decision 03.12.2026: re-encode first, then one live test). ffmpeg works through stdin
  and stdout, nothing on disk, 30 s at most; the length is read from what is sent. Without ffmpeg, or
  when it fails, the voice goes as it came, as before. Not checked live yet.
- A fix around PyMax 2.5.0 bug #116 (open upstream): a sticker without `time` (sent from a third-party
  MAX app) as the last message of any chat broke the whole login, so the sidecar could not connect until
  someone wrote in that chat. The adapter now makes that field optional when it loads and rebuilds the
  PyMax models that hold a sticker (owner's decision 03.12.2026); it does nothing once PyMax fixes it.
- Upgrading: restart the sidecar after updating the plugin (`hermes max-messenger stop` / `start`, or
  `systemctl --user restart max-messenger`); an older sidecar does not know the new operations.
- Not checked live yet: deleting for everyone and its time limit in MAX, the shape of a forwarded copy
  read back (`link.chat_id`), both on a real install.

0.5.2 is the first tagged release (`v0.5.2`, on `main`). Earlier versions were never tagged; they are
in the history of `main` (developed on the `sidecar-v1` branch, merged by PR #7).

## 0.7.0 (2026-12-02) — the agent downloads a photo or file of a MAX message
- New tool `max_download {chat_id, message_id, index}`: one photo or file of a message (`index` is its
  position in `attachments` of `max_history`) is saved to `downloads/` in the plugin data dir, and the
  answer gives `path`, `kind`, `size` and, for a file, its `name`. The agent opens it with its own
  tools. A read: no human confirmation, the same access gate as `max_history`.
- The message is read again from MAX right before (`get_message`): a photo's link comes with it, a
  file's link is asked of MAX (`file_url` of 0.6.0, by the ids of the outer message, also for a
  forwarded file). Links and tokens never reach the answer or the log; the original file name is shown
  in the answer only cleaned and never logged. An error answer of MAX is `not_fetched`, not a crash.
- Up to 20 MB; a file whose size MAX gives over the limit is refused before its link is asked. Never
  downloaded: files MAX marks `unsafe` (as in the bridge), videos, voice messages, stickers.
- The name on disk is the plugin's own (`<chat>_<message>_<index>_<attachment id>` and a safe
  extension: from the original name, a photo's from its first bytes, else `.bin`); the original name
  is only shown, with path, control and bidi characters taken out. The file is written to a `.part` of
  its own, flushed to disk and renamed when whole; a disk that cannot take it is `not_saved`. The same
  attachment asked again returns the same file, after MAX is asked again whether the file is safe (a
  file it marks `unsafe` later is removed). Files not asked for in 24 hours are removed at the next
  download or sidecar start, also while MAX is away. The folder is `0700`, files `0600`.
- The tool waits up to 71 s (the sidecar's own worst case — the message read again, the link asked,
  the download — plus a margin); the other reads still wait 10 s.
- `max_history`: a forwarded message shows `forwarded: true`, the forwarded text when it has none of
  its own, and the forwarded attachments after its own, in the order `max_download` counts them.
- Reviewed by Codex and Fable 5.2 before release; their findings are in the bullets above.
- Not checked live yet: a download on a real install (needs a deploy).

## 0.6.0 (2026-12-02) — photos and files from MAX as real attachments
- Bridge, both layouts, off by default: with `bridge.media.enabled: true` a MAX message with one photo
  or one file lands as a Telegram photo or document (under its own name, with path, control and bidi
  characters taken out), the who/where line and the text as its caption. `bridge.media.max_mb`: the
  size limit, 1 to 50 (default 20). A reply to it goes to MAX as a reply to that message.
- The file link is asked of MAX right before the upload (`get_file_by_id`, a new adapter call
  `file_url`), never when the message is queued. A link that answers 403/404/410 is asked for once
  more; for a photo the message is read again (`get_message`).
- Never downloaded: a file MAX marks `unsafe`, a file over the limit (its size is known in advance).
  Those, a failed download and an attachment Telegram takes neither as a photo nor as a document go as
  text saying what it was (name, size) and to open it in MAX. A photo over 10 MB, or refused as a
  photo, goes as a document. One bad file never holds the queue.
- Telegram not reached, 5xx or 429: the queue waits, the attachment goes later; a file already
  downloaded waits in memory (one at a time) and is not asked of MAX again. An upload with no answer in
  time (`TelegramError.timed_out`, new) may have reached Telegram: nothing more is posted for it and
  the message counts as handled; a connection timeout counts as not reached. Media turned off while a
  post waits: it goes with marks, as before.
- MAX disconnected when a file's turn comes: the file waits up to 10 minutes for MAX (woken by the
  reconnection), then goes as text. A file name keeps its letters in the upload (not percent codes).
- Still marks: several photos or files in one message (albums), videos, stickers. Voice messages are
  unchanged.
- `media.fetch` holds a file once in memory (a growing `bytearray`, not chunks plus a joined copy).
- Privacy, documented in the README: files of other people land in the cloud of Telegram (in the group
  layout, before every member), and the Telegram adapter of Hermes caches an attachment that is
  replied to on the server's disk before the plugin's hook runs. The model never sees bridge topics.
- Spike on a live install (02.12.2026, `spike/media_check.py`, metadata only): photo links (`i.oneme.ru`)
  give the original as WebP without cookies or redirects and live about a day from when the message is
  read, also for old messages; file links (`fd.oneme.ru`) live 24 h, a forwarded file is reached with
  the ids of the outer message. No video, album or unsafe file was in the history, so those stay
  unchecked live.

## 0.5.2 (2026-12-02) — a pinned card of the person in each dialog topic
- Direct-chat layout: right after the first post of a dialog topic the bridge posts a card and pins it
  without a notification: `📇` the person's full names (first and last name; a second, different name
  of the profile as «также: …»), `📞` the phone number when `contact_phone` is on (or «MAX не показывает
  номер» when MAX does not give it), `🔗` the profile link when MAX gives one (it carries the nickname).
  Groups get no card. While MAX does not answer about the person the card waits (never posted half
  empty) and comes with a later post. A card Telegram does not pin stays unpinned (logged, no retry).
- Topics opened by 0.5.0 get their card once, after the next settings (`topics.card_message_id`, a new
  column added on open). The log has no names and no numbers.
- Docs: README in English and Russian rewritten for 0.5.2, with diagrams in `docs/` (generated by
  `docs/diagrams.py`); the bundled skill describes the bridge in a direct chat (the agent never sees its
  topics).

## 0.5.1 (not tagged) — summaries of long voice messages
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

## 0.5.0 (not tagged) — the bridge in a direct chat with the bot, one topic per MAX chat
- A positive `bridge.chat_id` puts the bridge in that person's direct chat with the bot (Threaded
  Mode): one topic per MAX chat, opened for the dialogs of the last 14 days when it is turned on (first
  post only, no archive) and for new chats with their first message. Every post of a chat goes to its
  topic; nothing goes to the chat without a topic. The group layout of 0.4 is unchanged.
- Anything the person writes in a topic goes to that MAX chat (`bridge_say`): text, photo, file, video,
  voice (as voice, with its length), forwards with a "Переслано от" line. Stickers, round videos, GIFs,
  contacts, locations, polls, albums and several files at once, forwards glued to a text, quotes of
  another chat and "!"/"/" lines do not. Texts glued together go as one message without a reply
  target; a glue the hook cannot tell apart does not go.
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

## 0.4.1 (not tagged) — what goes to MAX is the person's own reply
Found by a review (Codex gpt-6.2-astra) and checked on the Telegram adapter of Hermes 0.23.4:
- A text reply to a bridge voice post was refused as media: the adapter caches the replied-to voice into
  `media_urls`, retypes the event and adds a note with a file path to its text. The hook now takes the
  text and the media of the reply itself (`event.raw_message`), so such a reply goes to MAX as typed.
- Text messages sent within 1.5 s are glued by the adapter into one event (the first one's reply
  target): two replies to two people could go to the first. A glued event now sends nothing and the
  person is asked to send replies one by one.
- A message with any line starting with "!" never goes to MAX (was: only the first line).

## 0.4.0 (not tagged) — voice, contacts, hiding senders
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

## 0.3.0 (not tagged) — the sidecar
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

## 0.2.0 (not tagged) — probe build for live checks
- Access gate for every max_* tool: Telegram, direct chat, an id from `gateway_actor_ids`, a bound
  session (read with `bound_session_env`, so stale process variables never count). Cron refused.
- Send path without sending: `max_send_draft` posts the exact text (limit 3000 UTF-16) and returns
  a draft id; the `pre_tool_call` hook asks a human with a key unique to that draft;
  `post_approval_response` records a real "yes"; `max_send_confirm` needs that evidence, uses it
  once, and reports `probe_confirmed` without sending to MAX. One pending draft per session, 10 min.
- Bridge hook: a reply in the configured topic to a known bridge message is taken (`skip`) and never
  reaches the model, also when the hook fails; everything else flows as usual.
- Probe journal `probe.log` in the data dir: ids and flags only, no texts.

## 0.1.0 (not tagged)
- Skeleton: manifest v2 with `python_runtime: external`, six tools, three hooks, the
  `hermes max-messenger` CLI and a bundled skill. Tools report `not_set_up`, `setup_stale` or
  `sidecar_down`; sending is blocked by the `pre_tool_call` hook and refused by the tools.
- Passes `hermes plugins validate` and `hermes plugins doctor --ci` on Hermes 0.23.4.
