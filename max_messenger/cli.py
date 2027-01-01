"""`hermes max-messenger <command>`: run by a person in a terminal, in the Hermes CLI process.

Order of service commands: `stop → setup | login | logout → start`. `start` runs the sidecar in its
own session (it outlives the command); with a systemd user unit, use `systemctl --user` instead.
"""
import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from . import client
from ..sidecar import files

PLUGIN_DIR = Path(__file__).resolve().parent.parent
LOCK_FILE = client.LOCK_FILE
PYPI = "https://pypi.org/simple"
# The sidecar and its tools get these variables only: no tokens, no proxies, no pip configuration.
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
START_WAIT = 30.0
STOP_WAIT = 30.0
SETTLED = ("ready", "auth_required", "disconnected")

COMMANDS = {
    "setup": "Create the sidecar venv from the hash-pinned lock file (downloads from PyPI).",
    "login": "Sign in to MAX by QR code. Run it yourself in a terminal; the sidecar must be stopped.",
    "logout": "End the MAX session and delete it from this machine.",
    "start": "Start the sidecar.",
    "stop": "Stop the sidecar.",
    "status": "Show whether the sidecar is set up and running.",
    "reconnect": "Reconnect to MAX now, not with the next attempt (every 10 minutes while MAX does not answer).",
    "voice-summary": "Two lines about a voice file for the bridge (the sidecar runs it, not people).",
}
NEXT = {
    "auth_required": "Nobody is signed in, or MAX ended the session. Run `hermes max-messenger stop`, then "
                     "`hermes max-messenger logout` (it removes the old session, if there is one), then "
                     "`hermes max-messenger login`, then `hermes max-messenger start`.",
    "disconnected": "MAX does not answer; the sidecar tries again every 10 minutes. To try now, run "
                    "`hermes max-messenger reconnect`.",
}
STOP_FIRST = "The sidecar is running. Run `hermes max-messenger stop` first."


def setup_argparse(subparser) -> None:
    subs = subparser.add_subparsers(dest="max_command")
    for name, help_text in COMMANDS.items():
        parser = subs.add_parser(name, help=help_text)
        if name in ("setup", "logout"):
            parser.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")
        if name == "voice-summary":
            parser.add_argument("--in", dest="in_path", required=True, help="The voice file (OGG).")
            parser.add_argument("--out", dest="out_path", required=True, help="Where the JSON answer goes.")


def _stdin_isatty() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def handle(args, get_data_dir: Callable[[], Path], *, run=None, isatty=None, ask=input, voice=None) -> int:
    """`voice`: the `voice-summary` handler, bound by `register()` to the host's model and redaction."""
    run = run or subprocess.run
    isatty = isatty or _stdin_isatty
    command = getattr(args, "max_command", None)
    if command not in COMMANDS:
        print("Usage: hermes max-messenger {" + ",".join(COMMANDS) + "}")
        return 2
    if command == "voice-summary":
        return voice(args)
    data_dir = Path(get_data_dir())
    if command == "status":
        return _status(data_dir)
    if command == "setup":
        return _setup(data_dir, getattr(args, "yes", False), run=run, isatty=isatty, ask=ask)
    if command == "login":
        return _login(data_dir, run=run, isatty=isatty)
    if command == "logout":
        return _logout(data_dir, getattr(args, "yes", False), run=run, isatty=isatty, ask=ask)
    if command == "start":
        return _start(data_dir)
    if command == "stop":
        return _stop(data_dir)
    return _reconnect(data_dir)


def _env() -> dict:
    return {key: os.environ[key] for key in ENV_KEEP if key in os.environ}


def _ping(data_dir: Path) -> dict:
    return client.call(data_dir, "ping", {}, timeout=2)


def _not_stopped(data_dir: Path):
    """None when the sidecar is certainly not running, else a message saying why we cannot go on."""
    resp = _ping(data_dir)
    if resp.get("status") == "sidecar_down":
        return None
    if resp.get("status") == "pong":
        return STOP_FIRST
    return resp.get("hint") or resp.get("status")


def _consent(yes: bool, question: str, *, isatty, ask) -> bool:
    if yes:
        return True
    if not isatty():
        print(f"{question}\nRun it in a terminal, or add --yes.")
        return False
    return ask(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds") if ts else None


def _status(data_dir: Path) -> int:
    setup = client.setup_state(data_dir)
    out = {"setup": setup["status"]}
    if setup["status"] != "ok":
        out["hint"] = setup["hint"]
    else:
        resp = client.call(data_dir, "status", {}, timeout=3)
        state = resp.get("status")
        out["sidecar"] = {"state": state}
        if resp.get("ok"):
            out["sidecar"].update(pid=resp.get("pid"), generation=resp.get("generation"),
                                  account_id=resp.get("account_id"), since=_iso(resp.get("since")))
        hint = NEXT.get(state) or resp.get("hint") or setup.get("hint")
        if hint:
            out["hint"] = hint
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _setup(data_dir: Path, yes: bool, *, run, isatty, ask) -> int:
    from ..sidecar import lifecycle  # flock: linux and macos only
    reason = _not_stopped(data_dir)
    if reason:
        print(reason)
        return 1
    question = ("Setup downloads PyMax and its dependencies (some with native code) from PyPI, "
                "checked against the hashes in the lock file, into a venv in the plugin data dir. "
                "Continue?")
    if not _consent(yes, question, isatty=isatty, ask=ask):
        print("Setup cancelled; nothing was downloaded.")
        return 2
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # No socket does not mean no sidecar: one that is stopping closes the socket first and works on for seconds.
        with lifecycle.hold_lock(data_dir):
            return _build(data_dir, run)
    except lifecycle.Busy:
        print("The sidecar is still stopping, or another command of max-messenger is running. Nothing was changed; "
              "run `hermes max-messenger setup` again in a few seconds.")
        return 1


def _build(data_dir: Path, run) -> int:
    # From here until the end, the profile is "not set up": an interrupted setup never looks ready.
    (data_dir / client.SETUP_FILE).unlink(missing_ok=True)
    venv = data_dir / "venv"
    if venv.exists():
        shutil.rmtree(venv)
    env = _env()
    if run([sys.executable, "-m", "venv", str(venv)], stdin=subprocess.DEVNULL, env=env).returncode != 0:
        print("Creating the venv failed. Run `hermes max-messenger setup` again.")
        return 1
    venv_python = venv / "bin" / "python"
    pip = [str(venv_python), "-m", "pip", "install", "--isolated", "--no-input",
           "--disable-pip-version-check", "--no-deps", "--require-hashes", "--only-binary", ":all:",
           "--index-url", PYPI, "-r", str(LOCK_FILE)]
    if run(pip, stdin=subprocess.DEVNULL, env=env).returncode != 0:
        print("Installing from the lock file failed. Run `hermes max-messenger setup` again.")
        return 1
    files.write_private_json(data_dir / client.SETUP_FILE,
                             {"python": client.current_python(), "venv_python": str(venv_python),
                              "lock": client.lock_sum(LOCK_FILE)})
    print("Set up. Next: `hermes max-messenger login` (once), then `hermes max-messenger start`.")
    return 0


def _ready_python(data_dir: Path):
    setup = client.setup_state(data_dir)
    if setup["status"] != "ok":
        print(setup["hint"])
        return None
    return setup["venv_python"]


def _login(data_dir: Path, *, run, isatty) -> int:
    if not isatty():
        print("`login` shows a QR code and may ask for the 2FA password: run it yourself in a terminal.")
        return 2
    venv_python = _ready_python(data_dir)
    if venv_python is None:
        return 1
    reason = _not_stopped(data_dir)
    if reason:
        print(reason)
        return 1
    env = {**_env(), **({"TERM": os.environ["TERM"]} if "TERM" in os.environ else {})}
    # The one child that keeps the terminal: the QR code and the 2FA prompt are for the person.
    return run([str(venv_python), "-m", "sidecar.account", "login", str(data_dir)],
               cwd=PLUGIN_DIR, env=env).returncode


def _logout(data_dir: Path, yes: bool, *, run, isatty, ask) -> int:
    question = "Logout ends the MAX session of this install and deletes it from this machine. Continue?"
    if not _consent(yes, question, isatty=isatty, ask=ask):
        print("Logout cancelled.")
        return 2
    venv_python = _ready_python(data_dir)
    if venv_python is None:
        return 1
    reason = _not_stopped(data_dir)
    if reason:
        print(reason)
        return 1
    return run([str(venv_python), "-m", "sidecar.account", "logout", str(data_dir)],
               cwd=PLUGIN_DIR, env=_env(), stdin=subprocess.DEVNULL).returncode


def _start(data_dir: Path) -> int:
    venv_python = _ready_python(data_dir)
    if venv_python is None:
        return 1
    resp = _ping(data_dir)
    log_path = data_dir / "sidecar.log"
    if resp.get("status") == "pong":  # nothing to start; the exit code still says whether MAX is connected
        print(f"The sidecar is already running (pid {resp['pid']}).")
        proc = None
    elif resp.get("status") != "sidecar_down":
        print(resp.get("hint") or resp.get("status"))
        return 1
    else:
        files.rotate(log_path)
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.chmod(log_path, 0o600)
        try:
            proc = subprocess.Popen([str(venv_python), "-m", "sidecar.main", str(data_dir)], cwd=PLUGIN_DIR,
                                    stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=_env(),
                                    start_new_session=True)
        finally:
            os.close(fd)
    deadline = time.monotonic() + START_WAIT
    while time.monotonic() < deadline:
        state = client.call(data_dir, "status", {}, timeout=1)
        if state.get("status") in SETTLED:
            print(f"The sidecar is running (pid {state['pid']}): {state['status']}.")
            if state["status"] == "ready":
                return 0
            print(NEXT[state["status"]])
            return 1
        code = proc.poll() if proc is not None else None
        if code is not None and _ping(data_dir).get("status") != "pong":
            print(f"The sidecar exited with code {code}. See {log_path}.")
            return 1
        time.sleep(0.2)
    print(f"The sidecar is still starting. Check `hermes max-messenger status`; the log is {log_path}.")
    return 1


def _stop(data_dir: Path) -> int:
    from ..sidecar import lifecycle  # flock: linux and macos only
    resp = _ping(data_dir)
    if resp.get("status") == "sidecar_down":
        print("The sidecar is not running.")
        return 0
    if resp.get("status") != "pong":
        print(resp.get("hint") or resp.get("status"))
        return 1
    pid = resp["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_WAIT
    while time.monotonic() < deadline:
        # The socket goes first, the MAX connection closes after it (a few seconds). Only the free lock lets
        # `login`, `logout` and `start` go on.
        try:
            with lifecycle.hold_lock(data_dir):
                print("The sidecar is stopped.")
                return 0
        except lifecycle.Busy:
            time.sleep(0.2)
    print(f"The sidecar (pid {pid}) is still stopping. Check `hermes max-messenger status`.")
    return 1


def _reconnect(data_dir: Path) -> int:
    resp = client.call(data_dir, "reconnect", {}, timeout=5)
    state = resp.get("status")
    print(f"The sidecar: {state}.")
    if state in NEXT:
        print(NEXT[state])
        return 1
    if not resp.get("ok"):
        print(resp.get("hint", ""))
        return 1
    return 0
