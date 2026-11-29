"""Test helpers: load the plugin like Hermes does and give it a fake host context.

The repo root is the plugin directory (its name has a hyphen), so it is loaded under a
package name of our choosing, the way Hermes loads native plugins under a namespace.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = "max_messenger_plugin_under_test"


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
