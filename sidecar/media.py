"""Downloading a MAX voice message, photo or file for the bridge, into memory, with a hard limit.

Checked live on PyMax 2.5.0 (01.12.2026): a voice message is OGG/Opus, about 2.6 KB a second, behind
a signed https URL (`expires`, `signatureToken`) that answers without cookies and without redirects.
Photos and files (02.12.2026): the same kind of URL (`i.oneme.ru`, `fd.oneme.ru`; `expires` about a
day ahead, also for old messages read again), with `Content-Length`; a photo is the original, as WebP.
The URL is a secret while it lives: nothing here logs it, and a failure carries only a short code
(`MediaError.code`), never the text of the underlying exception, which may quote the URL.

Only https; a redirect or any answer but 200 is a failure; reading stops at `limit` bytes whether or
not the server says the size. aiohttp comes with the sidecar venv and is imported only when used.
"""
import struct
from urllib.parse import urlsplit

LIMIT = 10 * 1024 * 1024  # an hour of voice; Telegram takes voice files up to 50 MB from a bot
TIMEOUT = 30.0
CHUNK = 64 * 1024


class MediaError(Exception):
    def __init__(self, code):
        super().__init__(str(code))
        self.code = code


def _session(timeout):
    import aiohttp
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))


async def _read(url, limit, session_factory):
    async with session_factory() as session:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise MediaError(response.status)
            size = response.headers.get("Content-Length")
            if size is not None and size.isdigit() and int(size) > limit:
                raise MediaError("too_big")
            out = bytearray()  # grows in place: no list of chunks plus a joined copy (twice the file)
            async for chunk in response.content.iter_chunked(CHUNK):
                if len(out) + len(chunk) > limit:
                    raise MediaError("too_big")
                out += chunk
            return out


async def fetch(url, *, limit: int = LIMIT, timeout: float = TIMEOUT, session_factory=None) -> bytearray:
    """The whole file at `url` (held once in memory), or `MediaError`."""
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or not parts.hostname:
        raise MediaError("not_https")
    try:
        return await _read(url, limit, session_factory or (lambda: _session(timeout)))
    except MediaError:
        raise
    except Exception as exc:  # network, timeout, TLS: the text may quote the URL, keep only the type
        raise MediaError(type(exc).__name__) from None


def photo_name(data) -> str:
    """A file name for a photo, from its first bytes: MAX serves WebP (checked live 02.12.2026)."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "photo.webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "photo.png"
    return "photo.jpg"


def ogg_seconds(data: bytes):
    """The length in whole seconds of an Ogg/Opus voice message (Telegram's voice notes), from the
    granule position of its last page (48 kHz samples), or None when the bytes are not Ogg."""
    at = data.rfind(b"OggS")
    if at < 0 or len(data) < at + 14:
        return None
    granule = struct.unpack_from("<q", data, at + 6)[0]
    return max(1, round(granule / 48000)) if granule > 0 else None
