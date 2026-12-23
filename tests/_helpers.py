"""Test helpers: load the plugin like Hermes does and give it a fake host context.

The repo root is the plugin directory (its name has a hyphen), so it is loaded under a
package name of our choosing, the way Hermes loads native plugins under a namespace.
"""
import asyncio
import importlib
import importlib.util
import inspect
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = "max_messenger_plugin_under_test"
# The sidecar needs unix sockets and flock; the plugin declares `platforms: [linux, macos]`.
POSIX = os.name == "posix"
if not POSIX:
    # The lock of the sidecar can be tested on Windows too: `msvcrt` stands in for `flock` (a second handle is
    # refused, closing the file lets go).
    import msvcrt
    import types

    def _flock(fd, flags):
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            raise BlockingIOError() from None
    sys.modules.setdefault("fcntl", types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=_flock))


def on_loop(callback):
    """A hook called as the gateway of Hermes does (`ainvoke_hook`): on an event loop, awaited when it gives an
    awaitable. Returns its answer once what it left running in the background is done."""
    async def main(**kwargs):
        answer = callback(**kwargs)
        if inspect.isawaitable(answer):
            answer = await answer
        while rest := asyncio.all_tasks() - {asyncio.current_task()}:
            await asyncio.wait(rest)
        return answer
    return lambda **kwargs: asyncio.run(main(**kwargs))


def sidecar_module(name):
    """A module of the sidecar package, imported the way the sidecar runs (`python -m sidecar.main`
    from the plugin directory)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    return importlib.import_module(f"sidecar.{name}")


def plugin_module(name):
    """A module of the plugin package as Hermes loads it."""
    plugin = load_plugin()
    return importlib.import_module(f"{plugin.__name__}.max_messenger.{name}")


def load_plugin():
    if PKG in sys.modules:
        return sys.modules[PKG]
    spec = importlib.util.spec_from_file_location(
        PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = module
    spec.loader.exec_module(module)
    return module


def manifest_list(key):
    """Items of a top-level `key:` list in plugin.yaml (stdlib only, no PyYAML)."""
    items, inside = [], False
    for line in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}:"):
            inside = True
            continue
        if inside:
            if line.startswith("  - "):
                items.append(line[4:].strip())
            elif line and not line.startswith(" "):
                break
    return items


class FakeCtx:
    """Records what register() asks of the host. Settings come from a plain dict."""

    def __init__(self, settings=None):
        self.settings = settings or {}
        self.tools = {}
        self.hooks = {}
        self.cli = {}
        self.skills = {}
        self.idle_tasks = {}
        self.aux_tasks = {}
        self.llm = None          # the host's model facade: a test puts a stand-in here
        self.redact_text = None  # the host's redaction: likewise

    def register_auxiliary_task(self, key, *, display_name, description, defaults=None, inherit_from=None):
        self.aux_tasks[key] = {"display_name": display_name, "description": description,
                               "defaults": defaults, "inherit_from": inherit_from}

    def register_idle_task(self, name, fn, *, interval_hours, min_idle_hours=2.0, first_run="defer"):
        self.idle_tasks[name] = {"fn": fn, "interval_hours": interval_hours,
                                 "min_idle_hours": min_idle_hours, "first_run": first_run}

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_skill(self, name, path, description="", frontmatter=None):
        self.skills[name] = Path(path)

    def post_message(self, text):
        raise AssertionError("register() must not post anything")

    def get_config(self, key, default=None):
        node = self.settings
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node
