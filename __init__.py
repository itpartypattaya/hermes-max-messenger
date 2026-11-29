"""max-messenger: a Hermes plugin for a personal MAX account (unofficial, not affiliated with MAX / VK).

The plugin imports only the standard library and the public Hermes API. The MAX connection lives in
a sidecar process with its own venv; nothing here starts it, opens the network or touches the disk
at registration time.
"""
from pathlib import Path

from .max_messenger import cli, hooks, probe, schemas, tools
from .max_messenger.drafts import Drafts

PLUGIN_NAME = "max-messenger"


def _data_dir() -> Path:
    # Resolved on every call: it follows the active profile.
    from plugins.plugin_storage import plugin_data_dir
    return plugin_data_dir(PLUGIN_NAME)


def register(ctx):
    drafts = Drafts()
    log = probe.make_logger(_data_dir)
    handlers = tools.make_handlers(_data_dir, ctx.get_config, drafts=drafts,
                                   post_message=ctx.post_message, log=log)
    for schema in schemas.ALL:
        ctx.register_tool(name=schema["name"], toolset=PLUGIN_NAME, schema=schema,
                          handler=handlers[schema["name"]])
    for name, callback in hooks.make_hooks(_data_dir, ctx.get_config, drafts=drafts, log=log).items():
        ctx.register_hook(name, callback)
    ctx.register_cli_command(
        name=PLUGIN_NAME,
        help="Manage the MAX sidecar (setup, login, start, stop, status)",
        setup_fn=cli.setup_argparse,
        handler_fn=lambda args: cli.handle(args, _data_dir),
    )
    ctx.register_skill(PLUGIN_NAME, Path(__file__).parent / "skills" / PLUGIN_NAME / "SKILL.md",
                       description="How to read MAX chats and send from MAX safely")
