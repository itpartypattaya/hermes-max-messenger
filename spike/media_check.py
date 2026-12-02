"""Spike (0.6.0): what photos, files and videos of MAX look like to a bridge that reposts them.

    <data_dir>/venv/bin/python spike/media_check.py <data_dir> [days] [per_type]

Run it with the sidecar stopped: it restores the saved session (never QR) and takes the sidecar lock
itself. It reads the first page of chats and the last 30 messages of each dialog and group active in
the last [days] (default 30), counts what other people sent, and takes up to [per_type] (default 4)
photos, files and videos (the newest, the oldest, a forwarded one, one of several in a message, one
from a group). Each is requested and read into memory (a video: its first 64 KB) and dropped.

Prints metadata only: types, counts, sizes, ages, hosts, the names (never the values) of URL
parameters, how long a signed URL lives, HTTP codes and headers, the format sniffed from the first
bytes. No text, names, file names (only the extension), ids of people or chats, URLs or contents.
"""
import asyncio
import fcntl
import hashlib
import json
import os
import struct
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from pymax import ExtraConfig, WebClient
from pymax.api.messages.payloads import GetVideoPayload
from pymax.protocol import Opcode

LIMIT = 60 * 1024 * 1024
SNIFF = 64


class RestoreOnly:
    async def authenticate(self, app):
        raise RuntimeError("auth_required")


def code(value):
    return str(getattr(value, "value", value))


def url_facts(url):
    """Host, path extension, parameter names, a short hash to compare runs, and the lifetime left
    when a parameter looks like an expiry time (seconds or milliseconds since the epoch)."""
    if not isinstance(url, str):
        return {"url": None}
    parts = urlsplit(url)
    params = parse_qsl(parts.query, keep_blank_values=True)
    ext = os.path.splitext(parts.path)[1].lower()[:8]
    facts = {"scheme": parts.scheme, "host": parts.hostname, "path_ext": ext or None,
             "params": sorted({k for k, _ in params}), "hash": hashlib.sha256(url.encode()).hexdigest()[:8]}
    now = time.time()
    for k, v in params:
        if "exp" in k.lower() and v.isdigit():
            value = int(v)
            value = value / 1000 if value > 10 ** 12 else value
            facts.setdefault("lives_s", {})[k] = round(value - now)
    return facts


def dims(data):
    """(width, height) of a JPEG, PNG or WebP from its header, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        if data[12:16] == b"VP8X":
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return w, h
        if data[12:16] == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return w & 0x3FFF, h & 0x3FFF
        return None
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + length
    return None


def sniff(head):
    if head.startswith(b"#EXTM3U"):
        return "hls"
    if head[4:8] == b"ftyp":
        return "mp4:" + head[8:12].decode("ascii", "replace")
    if head[:2] == b"\xff\xd8":
        return "jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF":
        return "riff:" + head[8:12].decode("ascii", "replace")
    if head[:5] == b"%PDF-":
        return "pdf"
    if head[:2] == b"PK":
        return "zip"
    if head[:2] == b"MZ":
        return "exe"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm/mkv"
    return "other"


async def download(session, url, max_read=LIMIT):
    """GET without redirects or cookies, into memory, and what came back (never the URL)."""
    out = {}
    t0 = time.monotonic()
    try:
        async with session.get(url, allow_redirects=False) as resp:
            out["status"] = resp.status
            out["content_type"] = resp.headers.get("Content-Type")
            length = resp.headers.get("Content-Length")
            out["content_length"] = int(length) if length and length.isdigit() else None
            out["content_disposition"] = "Content-Disposition" in resp.headers
            out["accept_ranges"] = resp.headers.get("Accept-Ranges")
            out["cache_control"] = resp.headers.get("Cache-Control")
            if 300 <= resp.status < 400:
                out["redirect_host"] = urlsplit(resp.headers.get("Location", "")).hostname
                return out, None
            if resp.status != 200:
                return out, None
            data = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > max_read:
                    out["read_stopped_at"] = len(data)
                    break
            out["bytes"] = len(data)
            out["sniff"] = sniff(bytes(data[:SNIFF]))
            out["seconds"] = round(time.monotonic() - t0, 1)
            return out, bytes(data)
    except Exception as exc:
        out["error"] = type(exc).__name__
        return out, None


async def photo(session, a):
    rec = {"type": "PHOTO", "width": a.get("width"), "height": a.get("height"),
           "has_token": bool(a.get("photo_token")), "preview_bytes": len(a.get("preview_data") or b"")}
    url = a.get("base_url")
    rec["url"] = url_facts(url)
    if isinstance(url, str):
        got, data = await download(session, url)
        if data is not None:
            got["dims"] = dims(data)
        rec["get"] = got
    return rec


async def file(client, session, chat_id, message, outer, a):
    rec = {"type": "FILE", "size": a.get("size"), "ext": os.path.splitext(a.get("name") or "")[1].lower()[:8] or None,
           "has_token": bool(a.get("token"))}
    tries = [("outer", chat_id, outer["id"])]
    if message is not outer:  # forwarded: the ids of the original message too
        link = outer.get("link") or {}
        if isinstance(link.get("chat_id"), int) and isinstance(message.get("id"), int):
            tries.append(("original", link["chat_id"], message["id"]))
        tries.append(("outer_chat_original_message", chat_id, message.get("id")))
    rec["requests"] = []
    for label, c, m in tries:
        entry = {"ids": label}
        try:
            req = await asyncio.wait_for(client.get_file_by_id(c, m, a["file_id"]), timeout=8)
        except Exception as exc:
            entry["error"] = type(exc).__name__
            rec["requests"].append(entry)
            continue
        if req is None:
            entry["result"] = None
            rec["requests"].append(entry)
            continue
        entry["unsafe"] = req.unsafe
        entry["url"] = url_facts(req.url)
        got, data = await download(session, req.url)
        if data is not None:
            got["matches_size"] = len(data) == a.get("size")
        entry["get"] = got
        rec["requests"].append(entry)
        break
    return rec


async def video(client, session, chat_id, message_id, a):
    rec = {"type": "VIDEO", "duration": a.get("duration"), "width": a.get("width"), "height": a.get("height"),
           "video_type": a.get("video_type"), "thumbnail": url_facts(a.get("thumbnail")),
           "preview_bytes": len(a.get("preview_data") or b"")}
    try:
        frame = await asyncio.wait_for(client._app.invoke(Opcode.VIDEO_PLAY, GetVideoPayload(
            chat_id=chat_id, message_id=message_id, video_id=a["video_id"]).to_payload()), timeout=8)
        payload = frame.payload or {}
    except Exception as exc:
        rec["play_error"] = type(exc).__name__
        return rec
    rec["play_keys"] = sorted(payload)
    rec["play_types"] = {k: type(v).__name__ for k, v in payload.items()}
    rec["play_urls"] = {k: url_facts(v) for k, v in payload.items() if isinstance(v, str) and v.startswith("http")}
    try:
        req = await asyncio.wait_for(client.get_video_by_id(chat_id, message_id, a["video_id"]), timeout=8)
    except Exception as exc:
        rec["request_error"] = type(exc).__name__
        return rec
    if req is None:
        rec["request"] = None
        return rec
    rec["external"] = req.external if isinstance(req.external, bool) or req.external is None else "str"
    rec["cache"] = req.cache
    rec["url"] = url_facts(req.url)
    if isinstance(req.url, str):
        rec["get"], _ = await download(session, req.url, max_read=64 * 1024)
    return rec


def kinds(owner):
    return [code(a.get("type")) for a in (owner or {}).get("attaches") or []]


async def main(data_dir, days, per_type):
    os.umask(0o077)
    fd = os.open(data_dir / "sidecar.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"status": "sidecar_running"}))
        return 1
    client = WebClient(session_name="session.db", work_dir=str(data_dir / "session"),
                       extra_config=ExtraConfig(reconnect=False, relogin=False, telemetry=False, log_level="WARNING"),
                       auth_flow=RestoreOnly())
    report = {"run_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    t0 = time.monotonic()
    try:
        await client.connect()
        me = client.me.contact.id
        now_ms = time.time() * 1000
        since = now_ms - days * 86400 * 1000
        chats = [c.model_dump() for c in await client.fetch_chats()]
        stats, shapes, exts, forwarded = Counter(), Counter(), Counter(), Counter()
        candidates = {"PHOTO": [], "FILE": [], "VIDEO": []}
        for chat in chats:
            ckind = code(chat.get("type"))
            if ckind not in ("DIALOG", "CHAT") or (chat.get("last_event_time") or 0) < since:
                continue
            history = [m.model_dump() for m in await client.fetch_history(chat["id"], backward=30)]
            stats["chats_read_" + ckind] += 1
            for m in history:
                if m.get("sender") == me or not isinstance(m.get("time"), int) or m["time"] < since:
                    continue
                stats["messages"] += 1
                outer = kinds(m)
                link = m.get("link") or {}
                inner_msg = link.get("message") if isinstance(link.get("message"), dict) else None
                if len(outer) > 1:
                    shapes["+".join(f"{k}x{n}" for k, n in sorted(Counter(outer).items()))] += 1
                if inner_msg is not None:
                    forwarded[code(link.get("type")) + ":" + ("+".join(kinds(inner_msg)) or "text")] += 1
                for owner in [m] + ([inner_msg] if inner_msg is not None else []):
                    for a in owner.get("attaches") or []:
                        kind = code(a.get("type"))
                        stats["attach_" + kind] += 1
                        if kind == "FILE":
                            exts[os.path.splitext(a.get("name") or "")[1].lower()[:8] or "none"] += 1
                        if kind in candidates:
                            candidates[kind].append({"chat_id": chat["id"], "chat_kind": ckind, "message": m,
                                                     "owner": owner, "attach": a, "multi": len(outer) > 1,
                                                     "forwarded": owner is not m,
                                                     "age_h": round((now_ms - m["time"]) / 3600000, 1)})
        report["stats"] = dict(stats)
        report["multi_attach_shapes"] = dict(shapes)
        report["forwarded_shapes"] = dict(forwarded)
        report["file_extensions"] = dict(exts)
        examples = []
        for kind, items in candidates.items():
            items.sort(key=lambda c: c["age_h"])
            chosen = []
            for pick in (items[:1], items[-1:], [c for c in items if c["forwarded"]][:1],
                         [c for c in items if c["multi"]][:1], [c for c in items if c["chat_kind"] == "CHAT"][:1]):
                for c in pick:
                    if all(c is not d for d in chosen):
                        chosen.append(c)
            examples += chosen[:per_type]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            out = []
            for c in examples:
                a, kind = c["attach"], code(c["attach"].get("type"))
                if kind == "PHOTO":
                    rec = await photo(session, a)
                elif kind == "FILE":
                    rec = await file(client, session, c["chat_id"], c["owner"], c["message"], a)
                else:
                    rec = await video(client, session, c["chat_id"], c["message"]["id"], a)
                rec.update({"chat_kind": c["chat_kind"], "age_h": c["age_h"], "multi": c["multi"],
                            "forwarded": c["forwarded"]})
                out.append(rec)
            report["examples"] = out
            # a photo URL read again through get_message: the same URL or a new one
            first = next((c for c in examples if code(c["attach"].get("type")) == "PHOTO" and not c["forwarded"]), None)
            if first is not None:
                fresh = await client.get_message(first["chat_id"], first["message"]["id"])
                if fresh is not None:
                    hashes = [url_facts(getattr(a, "base_url", None)).get("hash") for a in fresh.attaches]
                    report["photo_again"] = {"before": url_facts(first["attach"].get("base_url")).get("hash"),
                                             "via_get_message": hashes}
        report["status"] = "ok"
    finally:
        report["seconds"] = round(time.monotonic() - t0, 1)
        await client.close()
        os.close(fd)
        print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3, 4):
        print(__doc__)
        sys.exit(2)
    a = sys.argv
    sys.exit(asyncio.run(main(Path(a[1]).expanduser(), float(a[2]) if len(a) > 2 else 30,
                              int(a[3]) if len(a) > 3 else 4)))
