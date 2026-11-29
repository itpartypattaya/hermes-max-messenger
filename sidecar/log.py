"""Sidecar log: JSON lines on stderr (systemd keeps them in its journal).

Only the sidecar's own loggers (`max_messenger.sidecar.*`), which log codes and ids, keep their
message. A record of any library (PyMax, websockets, aiohttp) keeps its logger name, level and
exception type: library messages carry frames, names, phone numbers and tokens. Library records
below WARNING are dropped.
"""
import json
import logging
import sys
import time

OWN = "max_messenger.sidecar"
_handler = None
_saved_level = None


class _Handler(logging.Handler):
    def __init__(self, stream):
        super().__init__(logging.INFO)
        self.stream = stream

    def emit(self, record):
        own = record.name == OWN or record.name.startswith(OWN + ".")
        if not own and record.levelno < logging.WARNING:
            return
        out = {"time": round(time.time(), 3), "level": record.levelname, "logger": record.name}
        if own:
            out["message"] = record.getMessage()
        if record.exc_info and record.exc_info[0] is not None:
            out["error_type"] = record.exc_info[0].__name__
        try:
            self.stream.write(json.dumps(out, ensure_ascii=False) + "\n")
            self.stream.flush()
        except Exception:
            self.handleError(record)


def configure(stream=None):
    """Route every log record of the process through the filter above. Idempotent."""
    global _handler, _saved_level
    reset()
    root = logging.getLogger()
    _saved_level = root.level
    _handler = _Handler(stream if stream is not None else sys.stderr)
    root.addHandler(_handler)
    root.setLevel(logging.INFO)


def reset():
    global _handler, _saved_level
    if _handler is not None:
        root = logging.getLogger()
        root.removeHandler(_handler)
        root.setLevel(_saved_level)
        _handler = _saved_level = None
