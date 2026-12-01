# max-messenger for Hermes Agent

**Unofficial. Not affiliated with MAX / VK.** [По-русски](README.ru.md)

A Hermes plugin for your *personal* MAX account. The agent can read your chats and send a reply
after a human confirms it. An optional bridge mirrors incoming MAX messages into one Telegram
topic, where a reply goes back to MAX without the model.

**Status: 0.4.1, beta.** Reading and sending through the sidecar were checked on a live install.
Not checked live yet: the preview and the approval card in Telegram, and the bridge (both are
covered by tests).

## Before you use it
Read [Disclosure](#disclosure) and [Threat model](#threat-model). In short:
- PyMax, the client library, presents itself as the MAX web client. This breaks the MAX user
  agreement (clauses 4.3.7 and 4.3.10). MAX may ban the account; that risk is yours.
- Anyone who can run commands as the Hermes user, including the agent's own terminal tool, can
  read the MAX session and send messages from your account without any confirmation.

## How it is built
- **The plugin** runs inside Hermes. It imports only the standard library and the public Hermes
  API, and it never downloads, starts or updates anything on its own. Exceptions (`hermes plugins
  validate` names them): the session checks of the tools, and Hermes speech-to-text
  (`tools.transcription_tools.transcribe_audio`, as Hermes' own plugins call it) for voice summaries.
  If a Hermes update moves it, voice messages simply come without a summary.
- **The sidecar** is a separate process with its own venv (`python_runtime: external`). It is the
  only owner of the MAX connection and session. The plugin talks to it over a unix socket (`0600`,
  owner checked) in the plugin data dir.
- One sidecar per Hermes profile; one MAX account per profile. Nothing starts the sidecar
  implicitly: you start it, or a systemd user unit does.
- The client library is [PyMax](https://pypi.org/project/maxapi-python/) 2.5.0 (unofficial,
  third party), installed from a hash-pinned lock file.

## Requirements
- Linux or macOS (unix socket, `flock`). Windows is not supported.
- Hermes `>=0.23.4`; the sidecar venv uses the same Python as Hermes (3.11 or newer).
- Checked live on Linux x86_64 with Python 3.11. CI installs the lock on Linux x86_64 and macOS
  arm64 with Python 3.11 and 3.14.
- Sending works only from Telegram through the Hermes gateway in this version. Reading also works
  in CLI, TUI and Desktop sessions if you allow it.

## Install
1. Install and enable the plugin:
   `hermes plugins install itpartypattaya/hermes-max-messenger --enable`.
2. Build the sidecar venv: `hermes max-messenger setup`. It asks before it downloads PyMax and its
   dependencies from PyPI. Only wheels, only from `pypi.org`, every file checked against the hashes
   in `sidecar/requirements.lock`; your `pip.conf` and extra indexes are ignored.
3. Sign in once: `hermes max-messenger login`. Run it yourself in a terminal. It shows a QR code;
   scan it in the MAX app on your phone and enter the 2FA password if you have one.
4. Start the sidecar: `hermes max-messenger start`, or install the systemd user unit from
   `contrib/max-messenger.service` (instructions inside the file).
5. Set who may use the tools (see [Settings](#settings)) and enable the `max-messenger` toolset
   for Telegram (`hermes tools`, or `platform_toolsets.telegram` in `config.yaml`). Restart the
   gateway.
6. Check: `hermes max-messenger status`, then ask the agent in your Telegram DM "which MAX account
   is connected?".

Sending is off until you set `send_enabled: true`. Try reading first.

## Settings
`hermes plugins config max-messenger`, or `plugins.entries.max-messenger.settings` in `config.yaml`.

| Setting | Default | Meaning |
|---|---|---|
| `gateway_actor_ids` | `[]` | Telegram user ids allowed to use the `max_*` tools. Empty: nobody. |
| `gateway_dm_only` | `true` | Tools work only in a direct chat with the bot. |
| `allow_local_sessions` | `false` | Allow reading from CLI, TUI, Desktop and ACP sessions. Never kanban, cron or `hermes -z`. |
| `send_enabled` | `false` | Allow agent-initiated sends (draft, then human confirmation). |
| `bridge` | off | See [Bridge](#bridge). |

Every `max_*` call checks the context first: the gateway's Telegram platform, a DM (unless you
turn `gateway_dm_only` off), a user from `gateway_actor_ids`, a bound session. Anything unclear is
refused. Cron and kanban are always refused. Subagents inherit the user and can read.

Also narrow `approvals.approvers` in Hermes to the people who should confirm sends. By default
anyone allowed in the chat who sees the approval card can press it.

## Tools
`max_me`, `max_chats`, `max_history`, `max_send_draft`, `max_send_confirm`, `max_status`. The
bundled skill (`max-messenger:max-messenger`) tells the agent how to use them.

- Reading returns up to about 48 KB per call and a cursor for more. Attachments are shown by type
  only; files are not downloaded.
- Sending takes two steps. `max_send_draft` posts a preview in the chat: the recipient and the
  exact text, up to 3000 characters. `max_send_confirm` shows the Hermes approval card. The text
  goes to MAX only after a human says yes, and only once. "Once" is enough: "for this session" and
  "always" also count only for that one draft, but "always" leaves an unused entry in
  `command_allowlist`.
- After sending, the sidecar reads the message back from MAX: `sent_verified`, `sent_unverified`
  or `unknown`. It never retries on its own.

## Bridge
Off by default. Turning it on does not post your old messages.

```yaml
bridge:
  enabled: true
  chat_id: "-100…"          # a Telegram forum (supergroup) where the Hermes bot can post
  thread_id: "…"            # the topic
  allowed_user_ids: ["…"]   # Telegram users whose replies go to MAX
  moderator_ids: []         # Telegram users who may only hide and show senders (!скрыть, !вернуть)
  group_ids: []             # MAX group chats to mirror; direct chats are always mirrored
  contact_phone: false      # true: show the phone number of a contact someone shared
  voice_summary:
    enabled: false          # true: long voice messages get two lines about them (see below)
    min_seconds: 60         # from this length on
    hermes: ""              # path to `hermes` if it is neither on PATH nor in ~/.local/bin
```

- **MAX → Telegram.** Each incoming message in a MAX direct chat (and in the groups listed in
  `group_ids`) is posted in the topic by the Hermes bot: who wrote it, the text, `[фото]` / `[файл]`
  marks for attachments. A voice message comes as a Telegram voice message with its length (if the
  file cannot be fetched or Telegram does not take it, as a text saying to listen in MAX). A shared
  contact shows its name, and its phone number only with `contact_phone: true`. Channels and your own messages are never posted. At most 20 posts a
  minute; the rest go into one summary. After the sidecar was down, it posts a note that messages
  may be missing and then the ones it finds. The bridge's own messages are in Russian.
- **Telegram → MAX.** A reply in the topic to a bridge post by a user from `allowed_user_ids` goes
  to MAX as a reply to that message. No model and no confirmation: it is your own text. Text only.
  The outcome appears on your reply: 👍 when MAX has it, otherwise a short message (⚠️ sent but not
  checked, ❓ unknown, ❌ not sent and why). After ⚠️ or ❓ do not send again; look in MAX.
- **Hide a sender.** Reply `!скрыть` (or `!блок`) to a post: nothing from that MAX user comes into
  the topic any more; MAX itself is not touched, nothing is blocked there (block in the MAX app if
  you want). `!вернуть` shows them again, from then on. Allowed: `allowed_user_ids` and
  `moderator_ids`. A reply starting with `!` never goes to MAX; an unknown command gets a hint.
- **The model never sees bridge replies.** Replies to bridge posts, and to the bot's other posts in
  the topic (notes, summaries, answers), never reach the model; by anyone not allowed they go
  nowhere. A message in the topic that is not a reply to the bot reaches Hermes as usual.
- **Voice summaries** (`voice_summary.enabled: true`, both layouts). A voice message of `min_seconds` or more,
  once posted, gets two lines in its caption, so you can decide whether to listen: `🤖 О чём: …` and
  `👉 Итог: …` (what is asked or agreed, dates). The sidecar runs `hermes max-messenger voice-summary`
  for it, one voice message at a time, in a folder of its own that is deleted afterwards: Hermes
  speech-to-text (`stt.*`) makes the text, and the model of the plugin's slot
  `auxiliary.max_voice_summary` (unset: the main model) writes the two lines. The transcript stays in
  that short process's memory: it is not posted, saved or logged. The voice goes to your
  speech-to-text provider and the text to your model provider, so turn this on only if the people
  who write to you would agree. Up to 5 voice messages wait; a restart, a failure or a slow process
  (5 minutes) leaves the caption as it was. Needs `plugins.isolation: in_process` (the default):
  in `host` mode Hermes does not register plugin commands.
- The bot token is the Hermes `TELEGRAM_BOT_TOKEN`. The gateway hands it to the running sidecar
  over the socket, never in argv, environment or files. After a restart of the sidecar, the bridge
  wakes up with the next message to the bot (or within an hour).
- Limits: bridge posts are remembered for 90 days; a reply to an older post goes the usual Hermes
  way. Edits and deletions are not mirrored. MAX "muted" chats are mirrored too: PyMax does not
  report muting.

### Bridge in a direct chat with the bot (0.5.0)
With a positive `chat_id` (the id of a person, which is the id of their direct chat with the Hermes
bot) and no `thread_id`, the bridge lives in that direct chat, one topic per MAX chat. The bot needs
Threaded Mode (BotFather); the person may make topics of their own: those stay conversations with
the agent.

```yaml
bridge:
  enabled: true
  chat_id: "…"              # a person's Telegram id: their direct chat with the bot
  thread_id: ""
  allowed_user_ids: ["…"]   # that person
```

- **Topics.** Turning it on opens a topic for every MAX dialog with messages in the last 14 days
  (not for hidden people, not for the chat with yourself), with one first post each and no archive; a
  new person or a group from `group_ids` gets a topic with their first message. A topic is named after
  the person (a namesake gets the end of an id), a group as "👥 title". Every post of a MAX chat — its
  messages, voice messages, answers to commands, outcomes — goes to its topic, never to the chat
  without a topic. After a gap, a chat with more than the bridge reads says so in its topic. A topic
  Telegram refuses (deleted, closed) is made again once; a chat whose topic cannot be made waits
  10 minutes without holding the others (`max_status` counts them); three such chats in a row stop
  the bridge until new settings.
- **Anything the person writes in a topic goes to that MAX chat**, no reply needed: text, a photo, a
  file, a video, a voice message (as a voice message), a forward (marked "Переслано от …"). Not:
  stickers, round videos, GIFs, contacts, locations, polls, albums, several messages glued together,
  a quote of another chat, a line starting with "!" or "/". A file is fetched from Telegram (20 MB at
  most) and uploaded to MAX; a send counts as checked only when MAX has the attachment too.
- **The model never sees a bridge topic.** The hook takes (`skip`) every message in a topic of the
  bridge whatever `enabled` says, a reply quoting a message from MAX wherever it is typed, and every
  topic of that direct chat when it cannot read `bridge.db`; the rest of the chat flows to the agent.
- The plugin hands these settings to the sidecar by `bridge_configure_dm`; a sidecar of 0.4 does not
  know that operation, so it never posts into a direct chat, and `bridge_configure` of 0.5.0 refuses a
  direct chat. Roll back by setting `enabled: false` first.

#### `topics` in `bridge.db`: a contract for guards
An install may add its own guard plugin that keeps bridge topics from the model even when this plugin
is not loaded. It reads `<hermes home>/plugin-data/max-messenger/bridge.db`, never writes to it:

| column | meaning |
|---|---|
| `tg_chat_id`, `thread_id` | the Telegram direct chat and topic; primary key: one topic stands for one MAX chat |
| `max_chat_id` | the MAX chat of the topic |
| `current` | 1 for the topic the bridge posts to now; 0 for a topic it made again (kept: it still holds MAX messages) |
| `intro_message_id`, `created` | the first post of the topic; when the row was made |
| `card_message_id` | (0.5.2) the pinned card of the person: full names, phone number (with `contact_phone`), profile link; 0 for a group; NULL until posted |

Rows are never dropped. The rule for a guard: a message whose topic is a row of `topics` (any
`current`), or that quotes a message from such a topic → `skip`; `bridge.db` missing, unreadable or
without `topics` → `skip` for any topic of that chat.

## Commands
Run them yourself in a terminal on the Hermes machine. The order for service commands is
`stop → setup | login | logout → start`.

| Command | What it does |
|---|---|
| `hermes max-messenger setup` | Builds the sidecar venv from the lock file. Run again after Hermes moves to another Python (`setup_stale`). |
| `hermes max-messenger login` | QR sign-in. The sidecar must be stopped. |
| `hermes max-messenger logout` | Ends the MAX session and deletes it from this machine. |
| `hermes max-messenger start` / `stop` | Starts or stops the sidecar. With the systemd unit, use `systemctl --user` instead. |
| `hermes max-messenger status` | Setup, sidecar state, account id, a hint for the next step. |
| `hermes max-messenger reconnect` | After the sidecar gave up reconnecting (`disconnected`). |

The sidecar only restores a saved session. If MAX ends it, the state is `auth_required` and
nothing asks for a code or a QR on its own.

Disabling or removing the plugin in Hermes does **not** stop the sidecar: it keeps the MAX
connection, and the bridge keeps posting until you run `hermes max-messenger stop` (or stop the
unit).

## Disclosure
- **Unofficial client.** PyMax presents itself as the MAX web client and sends device
  fingerprints. This breaks clauses 4.3.7 and 4.3.10 of the MAX user agreement. The account may be
  banned.
- **Downloads.** Only `hermes max-messenger setup` downloads anything: PyMax 2.5.0 and its
  dependencies, some with native code (pydantic-core, zstandard, aiohttp, msgpack), from PyPI,
  checked against the hashes in the lock file, into a separate venv. The repository holds no
  binaries.
- **A long-running process.** The sidecar keeps a permanent connection to MAX. PyMax trusts an
  extra root certificate for its own uploads.
- **Secrets outside Hermes.** The MAX session is a SQLite file in the plugin data dir
  (`<HERMES_HOME>/plugin-data/max-messenger`, `0700`; files `0600`, with `-wal` and `-shm`). PyMax
  writes the token there and refreshes it when the server sends a new one. Exclude this directory
  from backups.
- **Network.** `api.oneme.ru` and other MAX hosts (sidecar); `api.telegram.org` (bridge only).
  No telemetry.
- **Where your messages go.** Into the agent's context, and so into session history and to your
  model provider, only through the tools. The full text of an outgoing message is shown in the
  chat before confirmation. With the bridge on, incoming MAX messages are visible to everyone in
  that Telegram topic.
- **The bridge hook** `pre_gateway_dispatch` sees every incoming gateway message before
  authorization and lets everything through except replies to bridge posts in the bridge topic.
  It reads the sidecar's `bridge.db` and spends at most 2 s on the sidecar.
- **Logs** hold codes, ids of drafts and counts. No message text, phone numbers, tokens or URLs.

## Threat model
What is protected:
- **A model misled by text it read** (a MAX message, a web page). It cannot send without a human
  yes in the approval card, the confirmation is bound to one draft, and the human sees the exact
  text first.
- **Other people in the Telegram chat.** The tools work only for `gateway_actor_ids`, by default
  only in a DM. Only `allowed_user_ids` can reply through the bridge.
- **Duplicates and unknown outcomes.** One send per draft. After `unknown` nothing is retried, and
  the next draft to that chat carries a warning.

What is not protected:
- **Anything running as the Hermes user**, including the agent's terminal tool, can read the
  session file or talk to the sidecar socket and send without confirmation. If that matters to
  you, keep terminal access away from people you do not trust, or deny it access to the plugin
  data dir.
- **Who pressed the button.** Hermes does not tell plugins who answered the approval card. The
  guarantee is "someone in `approvals.approvers` who saw the card", not "the account owner".
- **PyMax and its dependencies** run with your MAX session. The lock pins exact versions and
  hashes; it does not review the code.
- **MAX itself** sees everything, as with any MAX client.

## Revoke access
1. In the MAX app on your phone, end the session of this client in the list of active sessions.
   The sidecar then reports `auth_required`.
2. On the Hermes machine: `hermes max-messenger stop`, then `hermes max-messenger logout`.
3. Optionally remove the venv and the data dir: `<HERMES_HOME>/plugin-data/max-messenger`.

## Not in this version
Files (upload or download; incoming voice messages are the exception), forwarding, deleting,
sending voice, search, stories, several accounts,
Windows, sending from CLI, TUI or Desktop.

## License
MIT
