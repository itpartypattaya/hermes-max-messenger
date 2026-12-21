"""Runs the real sidecar lifecycle (lock, stale socket, serve, stop) with only the built-in `ping`.

    python tests/_sidecar_stub.py <data_dir> <ready_timeout_seconds> [<seconds the MAX connection takes to close>]

Prints one JSON line with the result of `lifecycle.run` when it returns. Used by
test_sidecar_lifecycle; MAX is not involved.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sidecar import lifecycle, protocol  # noqa: E402

close_seconds = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
result = lifecycle.run(Path(sys.argv[1]),
                       lambda: protocol.Dispatcher({}, on_close=lambda: asyncio.sleep(close_seconds)),
                       ready_timeout=float(sys.argv[2]))
print(json.dumps({"result": result}), flush=True)
sys.exit(lifecycle.exit_code(result))  # the same mapping `python -m sidecar.main` uses for systemd
