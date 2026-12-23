"""Where the sidecar lives, whether it can be used, and the one way to talk to it.

The plugin data dir (`<hermes home>/plugin-data/max-messenger/`) holds:
- `setup.json`, written by `hermes max-messenger setup`: which Python built the venv, where the
  venv interpreter is, and the sha256 of the lock file it was built from (none in one of 0.10.1);
- `sidecar.sock`, the unix socket of the running sidecar.
"""
import hashlib
import json
import os  # noqa: F401 - the owner check in protocol.call uses os.getuid; tests patch it here
import sys
from pathlib import Path

from ..sidecar import protocol

SETUP_FILE = "setup.json"
LOCK_FILE = Path(__file__).resolve().parent.parent / "sidecar" / "requirements.lock"
REBUILD = "Run `hermes max-messenger stop`, then `setup`, then `start`."
SOCKET_NAME = protocol.SOCKET_NAME


def current_python() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def call(data_dir, op: str, args: dict, timeout: float) -> dict:
    """One request to the sidecar of this profile; never raises, never waits past `timeout`."""
    return protocol.call(Path(data_dir) / SOCKET_NAME, op, args, timeout)


def lock_sum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def setup_state(data_dir: Path) -> dict:
    """`{"status": "ok", "venv_python": Path}` (with a `hint` when the venv may be out of date) or
    `not_set_up` / `setup_stale` with a `hint`."""
    try:
        setup = json.loads((data_dir / SETUP_FILE).read_text(encoding="utf-8"))
        python, venv_python, built_from = setup["python"], Path(setup["venv_python"]), setup.get("lock")
    except FileNotFoundError:
        return {"status": "not_set_up", "hint": "Run `hermes max-messenger setup` in a terminal."}
    except (ValueError, KeyError, TypeError):
        # Our own file, half-written (setup interrupted) or edited by hand: treat it as absent.
        return {"status": "not_set_up",
                "hint": "The setup record is damaged. Run `hermes max-messenger setup` again."}
    if python != current_python() or not venv_python.exists():
        return {"status": "setup_stale",
                "hint": "The sidecar venv was built by another Python or is gone. "
                        "Run `hermes max-messenger setup` again."}
    if built_from is None:  # a venv of 0.10.1 or earlier works on; whether its libraries are the current ones is unknown
        return {"status": "ok", "venv_python": venv_python,
                "hint": "The sidecar venv was built by an older version of the plugin; its libraries may be out of "
                        f"date. {REBUILD}"}
    if built_from != lock_sum(LOCK_FILE):
        return {"status": "setup_stale",
                "hint": f"The plugin was updated and needs other versions of its libraries. {REBUILD}"}
    return {"status": "ok", "venv_python": venv_python}


def probe(data_dir: Path) -> dict:
    """State of the sidecar as seen from this process: a dict with `status` (and a `hint`)."""
    setup = setup_state(data_dir)
    if setup["status"] != "ok":
        return setup
    resp = call(data_dir, "status", {}, timeout=2)
    return {k: v for k, v in resp.items() if k in ("status", "hint")}
