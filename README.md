# max-messenger for Hermes Agent

**Unofficial. Not affiliated with MAX / VK.**

A Hermes plugin for your *personal* MAX account: read chats, reply with human confirmation, and an
optional bridge that mirrors incoming MAX messages into one Telegram topic, where your reply goes
back to MAX without the model.

**Status: 0.1.0, skeleton.** The tools, hooks and CLI commands are registered, but nothing talks to
MAX yet: every tool reports `not_set_up` / `setup_stale` / `sidecar_down`, and sending is blocked.

## How it is built
- The plugin runs inside Hermes and imports only the standard library and the public Hermes API.
- The MAX connection lives in a separate **sidecar** process with its own venv
  (`python_runtime: external`), built by `hermes max-messenger setup` from a hash-pinned lock file.
  The client library is [PyMax](https://pypi.org/project/maxapi-python/) (unofficial).
- One sidecar per Hermes profile. Nothing starts it implicitly: you run it (or a systemd user unit).

## Before you use it
PyMax presents itself as the MAX web client. Using it may break the MAX terms of service, and the
account may be banned. Anyone who can run commands as the Hermes user, including the agent's own
terminal, can read the stored MAX session. A full disclosure and threat model will come with 1.0.

Platforms: Linux and macOS. Hermes `>=0.23.4`.

## License
MIT
