"""CI: `hermes max-messenger setup` builds a working sidecar venv on this Python, and refuses a lock
file whose hashes do not match what PyPI serves.

Usage: python .github/scripts/setup_check.py <empty work dir>
Downloads from PyPI, so it is not part of the unittest suite (which never touches the network).
"""
import re
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from _helpers import plugin_module  # noqa: E402

cli = plugin_module("cli")
client = plugin_module("client")
# The native wheels, PyMax itself, and the sidecar modules that import it.
IMPORTS = ("import pydantic_core, zstandard, msgpack, aiohttp, websockets, pymax; "
           "import sidecar.max_adapter, sidecar.account")


def setup(data_dir: Path) -> int:
    return cli.handle(types.SimpleNamespace(max_command="setup", yes=True), lambda: data_dir)


def main(work: Path) -> int:
    good = work / "good"
    if setup(good) != 0:
        print("FAIL: setup from the lock file failed")
        return 1
    state = client.setup_state(good)
    if state["status"] != "ok":
        print(f"FAIL: setup finished but the profile is {state['status']}")
        return 1
    subprocess.run([str(state["venv_python"]), "-c", IMPORTS], cwd=ROOT, check=True,
                   stdin=subprocess.DEVNULL)
    print("ok: the lock installs and imports")

    # Every hash of PyMax replaced: whichever file pip picks, it must refuse it.
    lock = cli.LOCK_FILE.read_text(encoding="utf-8")
    block = re.search(r"^maxapi-python==.*?(?=^\S)", lock, flags=re.M | re.S)
    tampered = lock.replace(block.group(0), re.sub(r"sha256:[0-9a-f]{64}", "sha256:" + "0" * 64,
                                                   block.group(0)))
    if tampered == lock:
        print("FAIL: found no PyMax hash to change")
        return 1
    bad_lock = work / "tampered.lock"
    bad_lock.write_text(tampered, encoding="utf-8")
    cli.LOCK_FILE = bad_lock
    bad = work / "bad"
    if setup(bad) == 0 or client.setup_state(bad)["status"] == "ok":
        print("FAIL: setup accepted a lock file with wrong hashes")
        return 1
    print("ok: a wrong hash is refused and the profile stays not set up")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
