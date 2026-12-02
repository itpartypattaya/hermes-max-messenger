"""The sidecar end of the unix socket. POSIX only (the plugin declares `platforms: [linux, macos]`).

The caller holds the sidecar lock: `asyncio` removes an existing socket file when it binds, so
`serve` must never run beside a live sidecar.
"""
import asyncio
import os

from . import protocol
from .protocol import SocketPathTooLong  # noqa: F401 - part of this module's interface


async def serve(path, dispatcher: protocol.Dispatcher):
    """Listen on `path` (mode 0600) and answer each request line with one response line."""
    protocol.check_socket_path(path)

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # over the stream limit: refuse and drop the connection
                    writer.write(protocol.encode(protocol.failure("bad_request")))
                    await writer.drain()
                    return
                if not line:
                    return
                try:
                    req = protocol.decode(line)
                except protocol.BadRequest:
                    writer.write(protocol.encode(protocol.failure("bad_request")))
                    await writer.drain()
                    return
                resp = await dispatcher.handle(req)
                try:
                    out = protocol.encode(resp)
                except protocol.TooLarge:
                    out = protocol.encode(protocol.failure("internal_error", resp.get("id"),
                                                           error_type="response_too_large"))
                writer.write(out)
                await writer.drain()
        except (ConnectionError, BrokenPipeError):
            return  # the caller went away; it already has its own timeout answer
        finally:
            writer.close()

    server = await asyncio.start_unix_server(connection, path=str(path), limit=protocol.MAX_LINE)
    os.chmod(path, 0o600)
    return server
