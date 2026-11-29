"""Spike: post one bridge-style message into a Telegram topic and remember its id.

    python3 spike/bridge_post.py <data_dir> <env_file> <chat_id> <thread_id> <text>

Reads TELEGRAM_BOT_TOKEN from <env_file> (never prints it), posts <text> without parse_mode, and
appends the new message_id to <data_dir>/bridge_probe.json, which the plugin's bridge hook reads.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path


def read_token(env_file: Path) -> str:
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "TELEGRAM_BOT_TOKEN":
            return value.strip().strip('"').strip("'")
    raise SystemExit("TELEGRAM_BOT_TOKEN not found")


def main(data_dir: Path, env_file: Path, chat_id: str, thread_id: str, text: str) -> int:
    os.umask(0o077)
    body = urllib.parse.urlencode({"chat_id": chat_id, "message_thread_id": thread_id, "text": text}).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{read_token(env_file)}/sendMessage", data=body)
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        print(json.dumps({"ok": False, "description": result.get("description")}))
        return 1
    message = result["result"]
    path = data_dir / "bridge_probe.json"
    known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"message_ids": []}
    known["message_ids"].append(message["message_id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(known), encoding="utf-8")
    tmp.replace(path)
    print(json.dumps({"ok": True, "message_id": message["message_id"],
                      "thread_id": message.get("message_thread_id"), "is_topic": message.get("is_topic_message")}))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 6:
        print(__doc__)
        sys.exit(2)
    a = sys.argv
    sys.exit(main(Path(a[1]).expanduser(), Path(a[2]).expanduser(), a[3], a[4], a[5]))
