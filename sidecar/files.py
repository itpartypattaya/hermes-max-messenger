"""Small file helpers shared by the plugin and the sidecar. Stdlib only."""
import json
import os
from pathlib import Path

LOG_LIMIT = 5 * 1024 * 1024


def write_private_json(path, value) -> None:
    """Write JSON readable by the owner only, atomically: a crash leaves the old file or the new one."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, json.dumps(value, ensure_ascii=False).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def rotate(path) -> None:
    """A log past LOG_LIMIT becomes `<name>.1`, in place of the one before it; the next write begins a new file."""
    path = Path(path)
    if path.exists() and path.stat().st_size > LOG_LIMIT:
        os.replace(path, path.with_name(path.name + ".1"))


def clear_dir(path) -> None:
    """Delete the files directly inside `path` (the session: `session.db`, `-wal`, `-shm`)."""
    path = Path(path)
    if not path.is_dir():
        return
    for child in path.iterdir():
        if child.is_file() or child.is_symlink():
            child.unlink()
