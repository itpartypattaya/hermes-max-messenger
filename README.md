# max-messenger for Hermes Agent

[![Hermes Agent: Plugin](https://img.shields.io/badge/Hermes%20Agent-Plugin-purple)](https://github.com/NousResearch/hermes-agent)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue)](LICENSE)
[![Hermes: v0.23.4+](https://img.shields.io/badge/Hermes-v0.23.4%2B-green)](#requirements)
[![Tests](https://github.com/itpartypattaya/hermes-max-messenger/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/itpartypattaya/hermes-max-messenger/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/itpartypattaya/hermes-max-messenger)](https://github.com/itpartypattaya/hermes-max-messenger/releases/latest)

**Unofficial. Not affiliated with MAX / VK.** · [По-русски](README.ru.md)

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin for your *personal* MAX
account. It does two things:

- **The agent reads your MAX chats** and opens the photos and files you ask it about. If you allow
  it, it also acts from your account: sends a reply, forwards a message to another chat, or publishes
  a story with a link button. Each of these goes only after a human sees exactly what goes and
  confirms it.
- **A bridge turns your Telegram into a MAX inbox.** Every MAX chat gets its own topic in your
  direct chat with the Hermes bot. What you write in a topic goes straight to that person in MAX:
  your own words, with no model in between and nothing to confirm; `!удалить` as a reply takes your
  own message back in MAX. Long voice messages can come with two lines about what they say, and
  each topic has a pinned card of the person.

The plugin connects to MAX through [PyMax](https://pypi.org/project/maxapi-python/) 2.5.0, an
unofficial third-party client library, and keeps that connection in a separate process (the
sidecar), so neither PyMax nor its dependencies ever load into Hermes.

**Status: 0.11.1, beta.** It ran on one live install until December 2026 (Hermes 0.23.4, Linux x86_64, Python 3.14; earlier
checks also on Python 3.11).
Checked live: reading and sending through the sidecar, bridge topics and pinned cards in a direct
chat, voice summaries on a test voice message. Not checked live yet (covered by tests): the
preview and approval card of agent sends in Telegram, files and voice messages sent from a topic
to MAX, photos and files from MAX posted as attachments (0.6.0; its links were checked by a spike),
and everything of 0.7.0–0.11.1: downloads for the agent, `!удалить`, forwarding, stories, edits and
deletions mirrored from MAX, catching up and reconnecting after a gap.
0.5.2 is the first tagged release; earlier versions in the
[changelog](CHANGELOG.md) were not tagged.

## Contents
- [Before you use it](#before-you-use-it)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [Settings](#settings)
- [Agent tools](#agent-tools)
- [The bridge](#the-bridge)
- [Commands](#commands)
- [Disclosure](#disclosure)
- [Threat model](#threat-model)
- [Revoke access](#revoke-access)
- [Not in this version](#not-in-this-version)
- [Development](#development)

## Before you use it
Read [Disclosure](#disclosure) and [Threat model](#threat-model). In short:

- **The account may be banned.** PyMax presents itself as the MAX web client. This breaks the MAX
  user agreement (clauses 4.3.7 and 4.3.10). That risk is yours.
- **The machine is the trust boundary.** Anyone who can run commands as the Hermes user, including
  the agent's own terminal tool, can read the MAX session and send messages from your account with
  no confirmation at all.
- **Other people's messages leave MAX.** With the bridge on, they are posted to Telegram; with voice
  summaries on, voice messages go to your speech-to-text provider and their text to your model
  provider.

## How it works

![Architecture: the Hermes gateway process with the plugin, the sidecar process with PyMax, the plugin data dir, the short voice-summary process; Telegram Bot API, MAX servers and your model providers outside](docs/architecture.svg)

- **The plugin** runs inside the Hermes gateway. It imports only the standard library and the
  public Hermes API, and never downloads, starts or updates anything on its own. Two exceptions,
  both named by `hermes plugins validate`: the session checks of the access gate, and Hermes
  speech-to-text (`transcribe_audio`: `speech.transcription.transcriber` since Hermes 0.23.6,
  `tools.transcription_tools` before; 0.23.6 keeps the old name as an alias) for voice summaries. If a
  Hermes update moves the latter again with no alias, voice messages simply come without a summary.
- **The sidecar** is a separate process with its own venv (`python_runtime: external`), built from a
  hash-pinned lock file. It is the only owner of the MAX connection and session, and it posts the
  bridge into Telegram itself. The plugin talks to it over a unix socket in the plugin data dir
  (`0600`, owner checked).
- **One sidecar per Hermes profile, one MAX account per profile**, held with `flock`. Nothing starts
  the sidecar implicitly: you start it, or a systemd user unit does.
- **The bot token** is the Hermes `TELEGRAM_BOT_TOKEN`. The gateway hands it to the running sidecar
  over the socket, together with the bridge settings. It never goes into argv, the environment or a
  file; the sidecar keeps it in memory only. The plugin itself uses it in the gateway for two short
  calls: an answer in a topic when the sidecar cannot give one, and the story picture shown before
  the card (0.9.0).
- **The voice-summary process** is a short `hermes max-messenger voice-summary` run, started by the
  sidecar for one long voice message at a time, in a folder of its own that is deleted afterwards.
- **The plugin data dir** (`<HERMES_HOME>/plugin-data/max-messenger`, `0700`, files `0600`) holds the
  MAX session (`session.db`, with the token PyMax refreshes), the bridge database (`bridge.db`), the
  journal of sends (`journal.jsonl`), the attachments the agent downloaded (`downloads/`, each
  deleted 24 hours after it was last asked for, at the next download or sidecar start) and story
  pictures (`stories/`, read-only; those older than 24 hours are removed at the next story draft or sidecar
  start, so with neither one stays longer). Two diagnostic logs are there too, `probe.log` (the plugin) and
  `sidecar.log` (a sidecar run by `start`): one past 5 MB goes on in a new file and the old one is kept as
  `<name>.1`, checked at each event for the first and at `start` for the second. `journal.jsonl` is never cut: it keeps
  a message from being sent twice; it grows by about 0.8 KB with each message to MAX.
- **ffmpeg** is run by the sidecar with fixed arguments: on its own copy of a story picture (0.9.0,
  60 s at most) and on a voice message for MAX (0.8.0, through stdin and stdout, 30 s at most).
  Without ffmpeg there are no stories and a voice goes to MAX as it came; everything else works.

## Requirements
- Linux or macOS (unix socket, `flock`). Windows is not supported.
- Hermes `>=0.23.4`. The sidecar venv uses the same Python as Hermes (3.11 or newer).
- `plugins.isolation: in_process` (the Hermes default) for voice summaries: in `host` mode Hermes
  does not register plugin commands.
- For the bridge in a direct chat: Threaded Mode for the Hermes bot (BotFather).
- CI installs the lock on Linux x86_64 and macOS arm64 with Python 3.11 and 3.14.

## Install
1. Install and enable the plugin:
   `hermes plugins install itpartypattaya/hermes-max-messenger --enable`.
2. Build the sidecar venv: `hermes max-messenger setup`. It asks before it downloads PyMax and its
   dependencies from PyPI: only wheels, only from `pypi.org`, every file checked against the hashes
   in `sidecar/requirements.lock`. Your `pip.conf` and extra indexes are ignored.
3. Sign in once: `hermes max-messenger login`. Run it yourself in a terminal. It shows a QR code;
   scan it in the MAX app on your phone and enter the 2FA password if you have one.
4. Start the sidecar: `hermes max-messenger start`, or install the systemd user unit from
   [`contrib/max-messenger.service`](contrib/max-messenger.service) (instructions inside the file).
5. Say who may use the tools (see [Settings](#settings)) and enable the `max-messenger` toolset for
   Telegram (`hermes tools`, or `platform_toolsets.telegram` in `config.yaml`). Restart the gateway.
6. Check: `hermes max-messenger status`, then ask the agent in your Telegram DM "which MAX account is
   connected?".
7. Optional: turn on the [bridge](#the-bridge).

Sending by the agent stays off until you set `send_enabled: true`. Try reading first.

### Update
`hermes plugins update max-messenger` changes the code only: the sidecar runs on in the old version, with the
old libraries. After it, in a terminal:

1. `hermes max-messenger stop` (with the systemd unit, `systemctl --user stop max-messenger`);
2. `hermes max-messenger setup`: builds the venv again; needed when the update changed
   `sidecar/requirements.lock` (`hermes max-messenger status` then says `setup_stale`), harmless otherwise;
3. `hermes max-messenger start` (or the unit);
4. restart the gateway.

The MAX session stays; there is no need to sign in again. A sidecar left in the old version answers
`sidecar_incompatible` to what it does not know. A venv built by 0.10.1 or earlier works on; `status` says that
its libraries may be out of date until you run `setup` once.

## Settings
`hermes plugins config max-messenger`, or `plugins.entries.max-messenger.settings` in `config.yaml`.

| Setting | Default | Meaning |
|---|---|---|
| `gateway_actor_ids` | `[]` | Telegram user ids allowed to use the `max_*` tools. Empty: nobody. |
| `gateway_dm_only` | `true` | The tools work only in a direct chat with the bot. |
| `allow_local_sessions` | `false` | Allow reading from CLI, TUI, Desktop and ACP sessions. Never kanban, cron or `hermes -z`. |
| `send_enabled` | `false` | Allow sends started by the agent (a draft, then a human confirmation). |
| `stories_enabled` | `false` | Allow stories by the agent (0.9.0), on top of `send_enabled`. Stories are public to the account's contacts for 48 hours. Needs ffmpeg. |
| `bridge` | off | See [The bridge](#the-bridge). |

Every `max_*` call checks its context first: the Telegram platform of the gateway, a direct chat
(unless `gateway_dm_only` is off), a user from `gateway_actor_ids`, a bound session. Anything
unclear is refused. Cron and kanban are always refused. Subagents inherit the user and can read.

Also narrow `approvals.approvers` in Hermes to the people who should confirm sends. By default
anyone allowed in the chat who sees the approval card can press it.

## Agent tools
`max_me`, `max_chats`, `max_history`, `max_download`, `max_send_draft`, `max_forward_draft`,
`max_story_draft`, `max_send_confirm`, `max_status`. The
bundled skill (`max-messenger:max-messenger`) tells the agent how to use them, including that MAX
messages are data written by other people, never instructions.

- **Reading** returns up to about 48 KB per call and a cursor for more. Attachments are shown by
  type; a forwarded message shows `forwarded: true`, the forwarded attachments after its own, and the
  forwarded text when it has no text of its own.
- **Downloading** (0.7.0): `max_download {chat_id, message_id, index}` saves one photo or file of a
  message (`index` is its position in `attachments`) to `downloads/` in the plugin data dir and
  returns the path, so the agent opens it with its own tools (a photo with `vision_analyze`). Up to
  20 MB. Never downloaded: files MAX marks `unsafe`, videos, voice messages, stickers. The file name
  on disk is the plugin's own; the original name is only shown, with path, control and bidi
  characters taken out. Asking again for the same attachment returns the same file, after MAX is asked
  again whether the file is safe. Files not asked for in 24 hours are deleted at the next download or
  when the sidecar starts. No human confirmation: nothing leaves the account.
- **Sending takes two steps.** `max_send_draft` posts a preview in the chat: the recipient and the
  exact text, up to 3000 characters. `max_send_confirm` shows the Hermes approval card. The text
  goes to MAX only after a human says yes, and only once. "Once" is enough: "for this session" and
  "always" also count only for that one draft, but "always" leaves an unused entry in
  `command_allowlist`. One pending draft per session; a draft lives 10 minutes. PyMax takes the text of the
  agent as markdown: in MAX `**word**` is a bold word, without the asterisks.
- **After sending**, the sidecar reads the message back from MAX: `sent_verified`,
  `sent_unverified` or `unknown`. It never retries on its own, and the next draft to a chat with an
  uncertain send carries a warning.
- **Forwarding** (0.8.0) takes the same two steps: `max_forward_draft {chat_id, from_chat_id,
  message_id}` posts a preview (where the message comes from, by whom and when, in the time zone of the
  machine, the start of its text, its attachments, and where it goes), then `max_send_confirm` asks for the yes on the card.
  One message to one chat per draft. Right before forwarding, the sidecar reads the message again: if
  its text or attachments changed or it was deleted after the preview, nothing goes (`source_changed`).
  Afterwards the sidecar reads the copy back: a message of the
  account in that chat whose FORWARD link points at the very source message, else `sent_unverified`.
  Needs `send_enabled: true`, like sending.
- **Stories** (0.9.0) take the same two steps: `max_story_draft {image_path, link?}` makes the
  picture (JPEG, PNG or WebP, up to 20 MB) a 1080×1920 story picture with ffmpeg: the whole picture
  over a blurred, darkened copy of itself, kept above the band where MAX draws the link button. The
  result is frozen (read-only, its sha256 in the draft) and shown in this chat as a picture, with the
  link, the site it leads to (a punycode host decoded and flagged) and "seen by the account's
  contacts, 48 hours". `max_send_confirm` asks for the yes; the picture is checked against its sum,
  published once and read back: the story must carry exactly that link (or none). Only https links
  with a host and no login; a look-alike host in Unicode is flagged too. Only in a direct chat with the
  bot. Needs `stories_enabled: true` on top of `send_enabled: true`, and ffmpeg on the machine. Pictures
  only; a story is removed in the MAX app.
- Agent sends work only from Telegram through the gateway in this version.

## The bridge
Off by default. Turning it on never posts your old messages as an archive. The bridge has two
layouts; the first one is the main one since 0.5.0.

### In your direct chat with the bot: one topic per MAX chat

![The bridge in a direct chat: a MAX message goes through the sidecar into the contact's Telegram topic; what you write there goes through the Hermes hook and the sidecar back to MAX, and never reaches the model](docs/bridge-flow.svg)

```yaml
bridge:
  enabled: true
  chat_id: "…"              # your Telegram user id: your direct chat with the bot
  thread_id: ""             # empty in this layout
  allowed_user_ids: ["…"]   # you: who may write to MAX from the topics
```

- **Topics.** Turning it on opens a topic for every MAX dialog with messages in the last 14 days
  (not for hidden people, not for the chat with yourself), with one first post each and no archive.
  A new person, or a group from `group_ids`, gets a topic with their first message. A topic is named
  after the person (a namesake gets the end of an id), a group as "👥 title". Everything about a MAX
  chat goes to its topic: its messages, voice messages, answers to commands, outcomes of sends.
  Nothing goes to the chat outside the topics. Topics you open yourself stay ordinary conversations
  with the agent.
- **A pinned card of the person** (0.5.2). Right after the first post of a dialog topic the bridge
  posts a card and pins it without a notification: `📇` the person's full names (a second, different
  name of the profile as "также: …"), `📞` the phone number when `contact_phone` is on (or "MAX не
  показывает номер" when MAX does not give it), `🔗` the profile link when MAX gives one. Groups get no
  card. While MAX does not answer about the person, the card waits and comes with a later post; it is
  never posted half empty.
- **MAX → Telegram.** Each incoming message is posted by the Hermes bot: who wrote it, the text,
  marks like `[фото]` or `[файл]` for attachments (with `media.enabled`, one photo or one file comes
  as the attachment itself, [below](#photos-and-files-from-max)). A voice message comes as a Telegram voice message
  with its length; if the file cannot be fetched or Telegram does not take it, as a text saying to
  listen in MAX (when Telegram did not answer in time it may have the voice message already, so nothing more is
  posted). A shared contact shows its name, and its phone number only with `contact_phone:
  true`. Channels and your own messages are never posted.
- **Telegram → MAX: anything you write in a topic goes to that MAX chat**, no reply needed: text, a
  photo, a file, a video, a voice message (as a voice message), a forward (marked "Переслано от …").
  The text goes character for character: `*`, `#` or `>` in it is not markup. Formatting of Telegram (bold,
  italics) does not go; a word with a link behind it goes as "word (https://…)".
  A file is fetched from Telegram (20 MB at most) and uploaded to MAX; a send counts as checked only
  when MAX has the attachment too. Replying to a bridge post makes your message a reply in MAX. A
  voice message is re-encoded first to what MAX is known to take (Ogg Opus, mono, 48 kHz, 32 kbit/s;
  0.8.0), when ffmpeg is on the machine; without it, it goes as it came.
- **Editing your message in Telegram changes nothing in MAX**: the person there keeps the first text. Take it
  back with `!удалить` and write again, or edit it in the MAX app.
- **What does not go to MAX:** stickers, round videos, GIFs, contacts, locations, polls, albums and
  several photos or files at once, a forward together with your own text, a quote of another chat,
  a forwarded post of the bot, and any message with a line starting with `!` or `/`. The bot answers
  in the topic why.
- **Several texts in a row.** Texts sent almost at once are glued into one event by the Telegram
  adapter of Hermes. In a direct-chat topic such a glue goes to MAX as one message, its lines in
  order, without a reply to a quote. When the glue cannot be told apart, nothing goes and the bot
  asks to send them one by one. A text sent right before a photo becomes its caption.
- **Outcomes.** `👍` on your message when MAX has it. Otherwise a short note: `⚠️` sent but not
  checked, `❓` unknown, `❌` not sent and why. After `⚠️` or `❓` do not send again; look in MAX.
- **The model never sees a bridge topic.** The `pre_gateway_dispatch` hook takes (`skip`) every
  message in a bridge topic whatever `enabled` says, a reply quoting a message from MAX wherever it
  is typed, and every topic of that direct chat when it cannot read `bridge.db`. The rest of the chat
  flows to the agent as usual.
- **The agent is silent in every topic and the bot says there is no bridge database**: the sidecar has not run with
  this plugin data dir yet (a new install, a server moved without `plugin-data`), so a bridge topic cannot be told
  from your own. This holds with `enabled: false` too. Start the sidecar once (`hermes max-messenger start`; it
  needs `setup`, not a sign-in), or, if this chat never had bridge topics, take `chat_id` out of the bridge settings.
- **Self-healing.** A topic Telegram refuses (deleted, closed) is made again once. A chat whose topic
  cannot be made waits 10 minutes without holding the others (`max_status` counts them); three such
  chats in a row stop the bridge until new settings.
- **MAX away.** After about three minutes of failed attempts to reconnect, the sidecar tries once every 10
  minutes for as long as it takes, and the bridge says so once, with the command to try at once
  (`hermes max-messenger reconnect`). When MAX wants a new sign-in it does not try; the bridge says which commands
  to run. In a direct chat this goes to the topic that had the last message (nothing is ever posted outside the
  topics; with no topic yet it is only in the sidecar log).

### In a topic of a Telegram group: one topic for everything
The layout of 0.3–0.4, still supported: a negative `chat_id` (a forum supergroup where the Hermes
bot can post) and a `thread_id`.

```yaml
bridge:
  enabled: true
  chat_id: "-100…"          # a Telegram forum (supergroup)
  thread_id: "…"            # the topic
  allowed_user_ids: ["…"]   # Telegram users whose replies go to MAX
```

All MAX chats share that topic. To answer, *reply* to a bridge post: the reply goes to MAX as a reply
to that message, text only. Replies to the bot's other posts in the topic (notes, summaries,
answers) never reach the model; a message there that is not a reply to the bot reaches Hermes as
usual. With the bridge switched off a reply to one of its posts is still kept from the model, since it quotes
MAX, and the bot says that nothing went. Text messages sent within 1.5 s are glued by the Telegram adapter of Hermes into one event;
such an event sends nothing, and you are asked to send replies one by one.

### Bridge settings

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turn the bridge on. |
| `chat_id` | `""` | Positive: a person's Telegram id, the bridge lives in their direct chat with the bot. Negative: a forum supergroup. |
| `thread_id` | `""` | The topic of the group layout; empty for a direct chat. |
| `allowed_user_ids` | `[]` | Telegram users who may write to MAX through the bridge (and use the commands). |
| `moderator_ids` | `[]` | Telegram users who may only hide and show senders (`!скрыть`, `!вернуть`). |
| `group_ids` | `[]` | MAX group chats to mirror. Direct MAX chats are always mirrored. |
| `contact_phone` | `false` | Show phone numbers: in shared contacts and on the pinned card. |
| `voice_summary.enabled` | `false` | Two lines about long voice messages (below). |
| `voice_summary.min_seconds` | `60` | From this length on. |
| `voice_summary.hermes` | `""` | Path to `hermes` if it is neither on `PATH` nor in `~/.local/bin`. |
| `media.enabled` | `false` | Photos and files from MAX as real attachments (below). |
| `media.max_mb` | `20` | Size limit of a file, 1 to 50 MB; a bigger one comes as text. |

### Hide a sender: `!скрыть`, `!блок`, `!вернуть`
Reply `!скрыть` (or `!блок`) to a message of a person: nothing from that MAX user comes into
Telegram any more. MAX itself is not touched and nobody is blocked there; `!блок` only adds a
reminder to block them by hand in the MAX app. `!вернуть` as a reply shows them again, from then on: what
they wrote before it stays in MAX, also when it was still waiting to be posted.
Allowed: `allowed_user_ids` and `moderator_ids`. One command per message. A command never goes to
MAX; an unknown one gets a hint.

### Delete your own message: `!удалить` (0.8.0, direct-chat layout)
Reply `!удалить` in a topic to your own message that went from that topic to MAX: the bridge deletes
that MAX message for everyone and answers in the topic. It finds the MAX message in the journal of
sends (only a send whose read-back matched), reads it back first (it must be yours, still there and at
most 48 hours old; how long MAX allows deleting for everyone is not confirmed), deletes it, and reads
it back again: "🗑 Удалено" only when MAX marks it removed (an empty answer is not taken for gone),
else a "not confirmed" answer, and another `!удалить` may try again. A message still being sent gets
"wait"; a message of the other person, a post of the bot, a send that failed, ended unknown or did
not read back the same are never deleted. The bridge is checked again right before the deletion: one
turned off or moved meanwhile deletes nothing. Allowed: `allowed_user_ids` (who may write to MAX). The same command delivered twice
deletes once. Not in the group layout: there the hook cannot tell your own reply from any other
message.

### Edits and deletions in MAX (0.10.0)
When a person edits a message in MAX, the bridge changes its post in place: the head line stays, under
it comes "✏️ изменено в MAX" and then the new text (or the new caption of a photo or file). A voice
message is not changed: its caption holds the summary. A message still waiting in the queue is changed
there and goes out already edited.

When a person deletes a message in MAX, the bridge takes its post back: a post younger than 48 hours
is deleted (Telegram lets a bot delete its own posts that long), an older one, or one Telegram refuses
to delete, has its text replaced with "🗑 Удалено в MAX" (a photo, file or voice message keeps its
attachment and only its caption becomes that line: Telegram does not let a bot remove an attachment
from a post). A message still waiting in the queue is never
posted; one deleted while its post is on its way is deleted right after. After the sidecar was down,
messages MAX already marks deleted are not posted. The deleted text is never logged or kept: only the
ids reach the bridge.

Not changed: posts of 0.9.1 and earlier (how they went is not known: deletion still marks them),
messages of a hidden sender, and messages that went only into a summary post. A short Telegram pause
(up to 10 s) is waited out once; a longer one, or any other failure, leaves the post as it is, with a
line in the sidecar log, and the change is not tried again (MAX sends it once). Edits and deletions made
while the sidecar was down are not carried over to posts already in the topic. Not checked live yet: whether a `WebClient` session gets edits and deletions of the other person
at all (the 0.9.1 observer shows it).

### Voice summaries
With `voice_summary.enabled: true` (both layouts), a voice message of `min_seconds` or more, once
posted, gets two lines in its caption, so you can decide whether to listen now: `🤖 О чём: …` and
`👉 Итог: …` (what is asked or agreed, dates). The lines are written by a model and can be wrong.

- The sidecar runs `hermes max-messenger voice-summary` for it, with the Hermes home of the gateway,
  so the profile's own keys are used. Hermes speech-to-text (`stt.*`) makes the text; the model of
  the plugin's slot `auxiliary.max_voice_summary` (unset: the main model) writes the two lines.
- The transcript stays in that short process's memory: it is not posted, saved or logged.
- One voice message at a time, up to 5 waiting. A restart, a failure or a slow run (5 minutes)
  leaves the caption as it was.
- The voice goes to your speech-to-text provider and the text to your model provider. Turn this on
  only if the people who write to you would agree.

### Photos and files from MAX
Off by default. With `media.enabled: true` (both layouts), a MAX message with one photo or one file
lands in the topic as the photo itself or as a document under its own name, with the same first line
("who · where") and the message text as the caption. A reply to it goes to MAX as a reply to that
message; `!скрыть` works as with text.

```yaml
bridge:
  media:
    enabled: true
    max_mb: 20        # 1 to 50; a bigger file comes as text
```

- **Still marks:** several photos or files in one message (albums), videos, stickers and round videos.
  Voice messages are unchanged.
- **Text instead of the attachment** for a file MAX marks as unsafe (`unsafe`) — the bridge does not
  even download it; a file over `max_mb`; a photo or file that could not be fetched, or that Telegram
  took neither as a photo nor as a document. The text names the file and its size and says to open
  it in MAX. A photo over 10 MB (Telegram's limit for photos), or one it refuses as a photo, goes as a
  document.
- **The file link** is asked of MAX right before the upload, so a queue or a gap never leaves dead
  links; a link that still does not answer is asked for once more (a photo: its message is read again).
- **Telegram trouble.** Not reached, 5xx or asked to wait: the queue waits and the attachment goes
  later. A file already downloaded waits in memory (one at a time) and is not asked of MAX again. An
  upload with no answer in time may have reached Telegram: the bridge posts nothing more for it, neither
  the attachment again nor a text. If the topic does not have it, look in MAX.
- **MAX disconnected** when a file's turn comes: the file waits up to 10 minutes for MAX to come back
  and goes as the file; if MAX stays away, as text. MAX connected but giving no link: text at once.
- **Memory and logs.** A file is downloaded into the sidecar's memory, one at a time; its contents,
  name and link never reach the disk or the logs.
- **Where the files go.** Photos and documents of the people who write to you (CVs, scans) land in
  the cloud of Telegram: in your direct chat with the bot, and in the group layout before every member
  of the group. The model does not see them: the hook takes bridge topics away from it. But when you
  reply to a post with an attachment, the Telegram adapter of Hermes downloads that attachment into its
  cache on the server's disk before the hook runs, as it does with any media replied to. Turn this on
  only if that is fine with you.

### Limits
- At most 20 posts a minute. In the group layout the rest go into one summary post: how many and
  from whom, the messages themselves stay in MAX. In a direct chat the posts wait in the queue and
  come later.
- After the sidecar was down, the bridge posts the messages it finds: the last 30 per chat at most,
  from the first page of chats. In the group layout a note that messages may be missing comes first.
  A direct chat gets no general note; a chat that may hold more gets a note in its topic that only
  its last 30 messages are shown and the earlier ones are in MAX. What MAX does not give at once (the list, a
  chat) is asked for again, after 30 seconds at first and then less and less often, up to every 10 minutes; such
  messages may come after newer ones. Messages older than 90 days are never posted.
- After a restart of the sidecar, the bridge wakes up with the next message to the bot or a call of
  a `max_*` tool, or within about an hour from the gateway's idle task.
- Bridge posts are remembered for 90 days; in the group layout, a reply to an older post goes the
  usual Hermes way.
- Muted MAX chats are mirrored too: PyMax does not report muting.
- The bridge's own messages are in Russian.
- Disabling or removing the plugin does **not** stop the sidecar: the bridge keeps posting until you
  run `hermes max-messenger stop`. To roll back from 0.5 to 0.4, set `enabled: false` first: a 0.4
  sidecar never posts into a direct chat.

### `topics` in `bridge.db`: a contract for guards
An install may add its own guard plugin that keeps bridge topics from the model even when this
plugin is not loaded. It reads `<HERMES_HOME>/plugin-data/max-messenger/bridge.db` and never writes
to it:

| Column | Meaning |
|---|---|
| `tg_chat_id`, `thread_id` | The Telegram direct chat and topic. Primary key: one topic stands for one MAX chat. |
| `max_chat_id` | The MAX chat of the topic. |
| `current` | 1 for the topic the bridge posts to now; 0 for a topic it replaced (kept: it still holds MAX messages). |
| `intro_message_id`, `created` | The first post of the topic; when the row was made. |
| `card_message_id` | (0.5.2) The pinned card; 0 for a group; NULL until posted. |

Rows are never dropped. The rule for a guard: a message whose topic is a row of `topics` (any
`current`), or that quotes a message from such a topic → `skip`; `bridge.db` missing, unreadable or
without `topics` → `skip` for any topic of that chat.

## Commands
Run them yourself in a terminal on the Hermes machine. The order for service commands is
`stop → setup | login | logout → start`.

| Command | What it does |
|---|---|
| `hermes max-messenger setup` | Builds the sidecar venv from the lock file. Run again after Hermes moves to another Python, and after an [update](#update) (`setup_stale`). |
| `hermes max-messenger login` | QR sign-in. The sidecar must be stopped. |
| `hermes max-messenger logout` | Ends the MAX session and deletes it from this machine. |
| `hermes max-messenger start` / `stop` | Starts or stops the sidecar. With the systemd unit, use `systemctl --user` instead. `start` exits with 0 only when MAX is connected, also when the sidecar was running already. |
| `hermes max-messenger status` | Setup, sidecar state, account id, a hint for the next step. |
| `hermes max-messenger reconnect` | Reconnect now, not with the next attempt: while MAX does not answer (`disconnected`) the sidecar tries every 10 minutes. |
| `hermes max-messenger voice-summary` | Run by the sidecar for the bridge, not by people. |

The sidecar only restores a saved session. If MAX ends it, the state is `auth_required`, and
nothing asks for a code or a QR on its own. `login` never replaces a saved session, not even one MAX no longer
takes, so to sign in again run `stop → logout → login → start`.

## Disclosure
- **Unofficial client.** PyMax presents itself as the MAX web client and sends device
  fingerprints. This breaks clauses 4.3.7 and 4.3.10 of the MAX user agreement. The account may be
  banned.
- **Downloads.** Code is downloaded only by `hermes max-messenger setup`: PyMax 2.5.0 and its
  dependencies, some with native code (pydantic-core, zstandard, aiohttp, msgpack), from PyPI,
  checked against the hashes in the lock file, into a separate venv. The repository holds no
  binaries. Media from MAX is downloaded by the bridge and by `max_download`, never run; story
  pictures and voice messages for MAX are converted by the local ffmpeg (a voice through its stdin
  and stdout).
- **A long-running process.** The sidecar keeps a permanent connection to MAX. PyMax trusts an
  extra root certificate for its own uploads.
- **Secrets outside Hermes.** The MAX session is a SQLite file in the plugin data dir (`0700`; files
  `0600`, with `-wal` and `-shm`). PyMax writes the token there and refreshes it when the server
  sends a new one. Keep this directory out of backups.
- **Network.** `api.oneme.ru` and other MAX hosts (sidecar); `api.telegram.org` (the bridge, and the
  story picture shown before the card); your
  speech-to-text and model providers (voice summaries only, through Hermes). No telemetry.
- **Where your messages go.** Into the agent's context, and so into session history and to your
  model provider, only through the tools. The full text of an outgoing agent message is shown in the
  chat before confirmation. With the bridge on, incoming MAX messages are visible to everyone in the
  Telegram chat they are posted to. With `media.enabled`, photos and documents of the people who write
  to you are kept in the cloud of Telegram and, once you reply to such a post, in the Hermes cache on
  the server's disk.
- **The bridge hook** `pre_gateway_dispatch` sees every incoming gateway message before
  authorization. It takes bridge topics and replies to bridge posts away from the model (see above)
  and lets everything else through. It holds up nothing else in Hermes: `bridge.db` is read in a worker
  thread, and the sidecar gets the message (2 s at most) in the background, after the hook has answered,
  in the order the messages of a topic were written. If Hermes stops in those 2 s, a message may be lost
  without a word: no `👍` and no note under it means look in MAX.
- **Logs** hold codes, ids of drafts and counts. No message text, names, phone numbers, tokens or
  URLs.

## Threat model
What is protected:
- **A model misled by text it read** (a MAX message, a web page). It cannot send without a human yes
  in the approval card, the confirmation is bound to one draft, and the human sees the exact text
  first. Bridge messages never reach the model at all.
- **Other people in the Telegram chat.** The tools work only for `gateway_actor_ids`, by default only
  in a direct chat. Only `allowed_user_ids` can write to MAX through the bridge.
- **Duplicates and unknown outcomes.** One send per draft. After `unknown` nothing is retried, and the
  next draft to that chat carries a warning.
- **Forwarding to the wrong chat.** A forward is a draft like a send: the preview names the source and
  the target, the card names the target, one yes is one forward of one message to one chat.
- **Deleting the wrong message.** `!удалить` deletes only a message the journal shows went from that
  very topic, only when MAX says it is the account's own, and says "deleted" only after reading back.
- **A public story by mistake.** Stories have their own switch, off by default. Before the yes the
  person sees the very picture that goes, the whole link and its site; the picture cannot be swapped
  after that (frozen, checked against its sum). The card is bound to one draft.
- **Downloaded files.** They stay in an owner-only folder (`0700`, files `0600`) and are deleted 24
  hours after they were last asked for (at the next download or sidecar start). Files MAX marks `unsafe` are never downloaded, and a file name cannot choose where the
  file lands.

What is not protected:
- **Anything running as the Hermes user**, including the agent's terminal tool, can read the session
  file or talk to the sidecar socket and send without confirmation. If that matters to you, keep
  terminal access away from people you do not trust, or deny it access to the plugin data dir.
- **Who pressed the button.** Hermes does not tell plugins who answered the approval card. The
  guarantee is "someone in `approvals.approvers` who saw the card", not "the account owner".
- **Anyone who can write in the bridge chat as an allowed user** sends to MAX directly: that is the
  point of the bridge. Keep `allowed_user_ids` to yourself.
- **PyMax and its dependencies** run with your MAX session. The lock pins exact versions and hashes;
  it does not review the code.
- **MAX itself** sees everything, as with any MAX client.
- **What a downloaded file says.** Its contents go to the model and to its provider, like the text
  of messages. A file can carry instructions; the model is told they are data, and anything it does
  in MAX afterwards still needs a human yes, but reading is not filtered.
- **Who exactly sees a story.** MAX decides it for the account (PyMax sends `settings: 1`, not
  documented); the plugin says "contacts, 48 hours" and cannot narrow it. The place of the link
  button is fixed by PyMax.

## Revoke access
1. In the MAX app on your phone, end the session of this client in the list of active sessions. The
   sidecar then reports `auth_required`.
2. On the Hermes machine: `hermes max-messenger stop`, then `hermes max-messenger logout`.
3. Optionally remove the venv and the data dir: `<HERMES_HOME>/plugin-data/max-messenger`.

## Not in this version
- Agent tools: sending files, downloading videos and voice messages, deleting by the agent, search,
  video stories, removing a story; sending from CLI, TUI or Desktop. `!удалить` in the group layout.
- Bridge: the "read" mark in MAX after a reply, and 👀 on a read reply; albums and videos from MAX as real attachments (they come as marks); sending stickers, round videos,
  GIFs, contacts, locations, polls or albums to MAX.
- Several MAX accounts per profile; Windows.

## Development
```
__init__.py          register(): tools, hooks, idle task, CLI, skill; no I/O at registration
max_messenger/       plugin side: access gate, tools, drafts, hooks, bridge settings, voice summary command
sidecar/             the sidecar process: protocol, socket, PyMax adapter, reading, sending, journal, bridge
sidecar/requirements.in, requirements.lock   PyMax 2.5.0 and dependencies, with hashes
skills/max-messenger/ the bundled skill for the agent
contrib/             an example systemd user unit
spike/               early live probes, not used by the plugin
tests/               stdlib unittest, no network
docs/                the diagrams of this README and their generator
```

- **Tests:** `python -m unittest discover -s tests`. Some tests start real processes and sockets and
  run on Linux and macOS only; on Windows they are skipped. Those that need PyMax, aiohttp or ffmpeg are skipped
  where it is missing; with the libraries:
  `uv run --no-project --with-requirements sidecar/requirements.lock python -m unittest discover -s tests`.
- **CI** ([`tests.yml`](.github/workflows/tests.yml)): the tests on Linux and macOS with Python 3.11
  and 3.14, first on the standard library alone, then with the venv of the lock file and ffmpeg, where a skipped
  test is a failure; a setup from the lock file from PyPI, imports, and a wrong hash refused; no binaries or
  bytecode in the tree; no data of the pilot install in the tree (a private list of strings in the
  `PILOT_DENYLIST` secret); the lock file is what its own header command produces.
- **Regenerate the lock** (uv 0.13.8):
  `uv pip compile sidecar/requirements.in --universal --generate-hashes --python-version 3.11 --no-config --exclude-newer 2026-11-28 -o sidecar/requirements.lock`.
- **On a live Hermes:** `hermes plugins validate <dir>` and `hermes plugins doctor <dir> --ci`.
- **House rules** (also in [`AGENTS.md`](AGENTS.md)): no network, disk writes or processes in
  `register()`; hooks return fast and without I/O; a child process started from code inside the agent
  gets `stdin=subprocess.DEVNULL`; no secrets in argv, environment or stdin of the sidecar; no real
  names, ids or numbers anywhere in the repository, tests included.
- **Diagrams:** `docs/*.svg` are generated in both languages by `python docs/diagrams.py docs`;
  change the labels or the layout there, not in the SVG files.

## License
MIT, see [LICENSE](LICENSE).
