"""Probe journal for the live checks (plan step 2): what Hermes actually passes to us.

One JSON line per event in `<data dir>/probe.log` (0600). Ids and flags only, never message text. Past
`files.LOG_LIMIT` it goes on in a new file (`files.rotate`).
"""
import json
import os
import time
from pathlib import Path
from typing import Callable

from ..sidecar import files


def make_logger(get_data_dir: Callable[[], Path]) -> Callable[..., None]:
    def log(event: str, **fields) -> None:
        line = json.dumps({"t": round(time.time(), 3), "event": event, **fields}, default=str)
        try:
            path = get_data_dir() / "probe.log"
            files.rotate(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass  # the journal is a diagnostic aid; losing a line must not break a tool or a hook
    return log
