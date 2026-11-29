"""`hermes max-messenger <command>`. In 0.1.0 only `status` works; the rest say so and fail."""
import json
from pathlib import Path
from typing import Callable

from . import client

COMMANDS = {
    "setup": "Create the sidecar venv from the hash-pinned lock file (downloads from PyPI).",
    "login": "Sign in to MAX by QR code. Run it yourself in a terminal; the sidecar must be stopped.",
    "logout": "End the MAX session and delete it from this machine.",
    "start": "Start the sidecar.",
    "stop": "Stop the sidecar.",
    "status": "Show whether the sidecar is set up and running.",
    "reconnect": "Reconnect after the sidecar gave up reconnecting on its own.",
}


def setup_argparse(subparser) -> None:
    subs = subparser.add_subparsers(dest="max_command")
    for name, help_text in COMMANDS.items():
        subs.add_parser(name, help=help_text)


def handle(args, get_data_dir: Callable[[], Path]) -> int:
    command = getattr(args, "max_command", None)
    if command == "status":
        print(json.dumps(client.probe(get_data_dir()), ensure_ascii=False, indent=2))
        return 0
    if command in COMMANDS:
        print(f"`hermes max-messenger {command}` is not available in this version yet.")
        return 2
    print("Usage: hermes max-messenger {" + ",".join(COMMANDS) + "}")
    return 2
