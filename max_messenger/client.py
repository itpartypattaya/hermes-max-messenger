"""Where the sidecar lives, whether it can be used, and the one way to talk to it.

The plugin data dir (`<hermes home>/plugin-data/max-messenger/`) holds:
- `setup.json`, written by `hermes max-messenger setup`: which Python built the venv and where the
  venv interpreter is;
- `sidecar.sock`, the unix socket of the running sidecar.
"""
import json
import os  # noqa: F401 - the owner check in protocol.call uses os.getuid; tests patch it here
import sys
from pathlib import Path

from ..sidecar import protocol

SETUP_FILE = "setup.json"
SOCKET_NAME = protocol.SOCKET_NAME


def current_python() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def call(data_dir, op: str, args: dict, timeout: float) -> dict:
    """One request to the sidecar of this profile; never raises, never waits past `timeout`."""
    return protocol.call(Path(data_dir) / SOCKET_NAME, op, args, timeout)


def setup_state(data_dir: Path) -> dict:
    """`{"status": "ok", "venv_python": Path}` or `not_set_up` / `setup_stale` with a `hint`."""
    try:
        setup = json.loads((data_dir / SETUP_FILE).read_text(encoding="utf-8"))
        python, venv_python = setup["python"], Path(setup["venv_python"])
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
    return {"status": "ok", "venv_python": venv_python}


def probe(data_dir: Path) -> dict:
    """State of the sidecar as seen from this process: a dict with `status` and a `hint`."""
    setup = setup_state(data_dir)
    if setup["status"] != "ok":
        return setup
    if not (data_dir / SOCKET_NAME).exists():
        return {"status": "sidecar_down", "hint": "Start it with `hermes max-messenger start`."}
    return {"status": "sidecar_incompatible",
            "hint": "This plugin version cannot talk to the sidecar yet. Update the plugin."}
