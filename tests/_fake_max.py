"""A fake MAX adapter for the send path: what the PyMax 2.5.0 adapter returns, without the network.

Shapes follow `model_dump()` of PyMax objects (seen live 29-30.11.2026): users carry `phone`,
attachments `url`/`token`, a message `sender`, `text`, `elements` (`type`, `from_`, `length`,
`attributes`), `link` (`type: REPLY`, `message`). PyMax formats markdown on the client
(`format_markdown`) and the server keeps the clean text plus elements; the fake does the same with
a tiny formatter: `*x*` → `x` + one STRONG element.
An element read back from MAX is not shaped like one `format_markdown` makes (seen live 30.11.2026,
the first live send): its start sits under `from` and `from_` is None (`Element.from_` has only a
serialization alias, so parsing keeps the server's `from` as an extra field).
"""
import asyncio


def from_server(elements):
    """Elements as `model_dump()` of a message read back from MAX."""
    return [{**e, "from": e.get("from_"), "from_": None} for e in elements]

ME = 1001
PEER = 2002
OTHER = 3003
SECRETS = ("+79991234567", "79991234567", "https://", "SECRET-TOKEN", "join/abc")


def user(uid, first, last=None):
    return {"id": uid, "names": [{"name": f"{first} {last}" if last else first, "first_name": first,
                                  "last_name": last, "type": "ONEME"}],
            "phone": 79991234567, "base_url": "https://i.example/u.jpg", "link": "https://max.example/u"}


def chat(cid, kind, participants, title=None):
    return {"id": cid, "type": kind, "title": title, "participants": {p: 0 for p in participants},
            "participants_count": len(participants), "last_event_time": 1_700_000_000_000,
            "link": "https://max.example/join/abc", "base_icon_url": "https://i.example/c.jpg"}


def message(mid, sender, text, t=1_700_000_000_000, link=None, elements=()):
    return {"id": mid, "chat_id": None, "sender": sender, "text": text, "time": t, "type": "USER",
            "attaches": [{"type": "PHOTO", "url": "https://cdn.example/f", "token": "SECRET-TOKEN"}],
            "elements": list(elements), "link": link, "status": None}


def fake_format(text):
    """Stand-in for PyMax `format_markdown`: one `*bold*` span at most."""
    first = text.find("*")
    second = text.find("*", first + 1) if first >= 0 else -1
    if first < 0 or second < 0:
        return text, []
    clean = text[:first] + text[first + 1:second] + text[second + 1:]
    return clean, [{"type": "STRONG", "from_": first, "length": second - first - 1, "attributes": None}]


class FakeMax:
    def __init__(self, chats=None, users=None, messages=None):
        self.chats = {c["id"]: c for c in (chats if chats is not None else [
            chat(11, "DIALOG", [ME, PEER]),
            chat(12, "CHAT", [ME, PEER, OTHER], title="Соседи"),
            chat(13, "DIALOG", [ME]),
        ])}
        self.people = {u["id"]: u for u in (users if users is not None else [
            user(PEER, "Олег", "Петров"), user(OTHER, "Ира"), user(ME, "Анна", "Смирнова")])}
        # (chat_id, message_id) → message, as the server keeps it
        self.store = {(11, 77): message(77, PEER, "Когда созвонимся? Мой номер +79991234567")}
        for key, m in (messages or {}).items():
            self.store[key] = m
        self.sent = []          # (chat_id, text, reply_to) as handed to PyMax
        self.calls = []         # every MAX request, by name
        self.delay = 0.0        # seconds every request waits
        self.send_delay = None  # seconds `send_message` waits (None: `delay`)
        self.send_error = None  # exception `send_message` raises after the request went out
        self.stored_text = None  # what the server keeps instead of the clean text (a mismatch)
        self.stored_sender = None
        self.stored_elements = None  # formatting the server keeps instead (a mismatch)
        self.drop_reply_link = False
        self.lose_sent = False   # `get_message` does not find the sent message
        self.forwarded = []      # (chat_id, message_id, source_chat_id) as handed to PyMax (0.8.0)
        self.drop_forward_link = False  # the forwarded copy reads back without its FORWARD link
        self._next_id = 500

    def me(self):
        return self.people[ME]

    def canonical(self, text):
        return fake_format(text)

    async def _wait(self, seconds=None):
        await asyncio.sleep(self.delay if seconds is None else seconds)

    async def chat(self, chat_id):
        self.calls.append("chat")
        await self._wait()
        return self.chats.get(chat_id)

    async def users(self, ids):
        self.calls.append("users")
        await self._wait()
        return [self.people[i] for i in ids if i in self.people]

    async def get_message(self, chat_id, message_id):
        self.calls.append("get_message")
        await self._wait()
        found = self.store.get((chat_id, message_id))
        return {**found, "chat_id": chat_id} if found else None  # PyMax fills chat_id here

    async def send_message(self, chat_id, text, reply_to=None, literal=False):
        self.calls.append("send_message")
        self.sent.append((chat_id, text, reply_to))
        await self._wait(self.send_delay)
        if self.send_error is not None:
            raise self.send_error
        clean, elements = (text, []) if literal else fake_format(text)
        self._next_id += 1
        quoted = self.store.get((chat_id, reply_to)) if reply_to else None
        link = {"type": "REPLY", "chat_id": chat_id, "message": quoted} if quoted else None
        kept = message(self._next_id, self.stored_sender or ME, self.stored_text or clean,
                       link=None if self.drop_reply_link else link,
                       elements=from_server(elements if self.stored_elements is None else self.stored_elements))
        kept["attaches"] = []
        if not self.lose_sent:
            self.store[(chat_id, kept["id"])] = kept
        return dict(kept)


    async def forward_message(self, chat_id, message_id, source_chat_id):
        """What PyMax 2.5.0 `forward_message` gives: a new message of the account in `chat_id`, empty text,
        `link` of type FORWARD with the source chat and the forwarded message (0.8.0)."""
        self.calls.append("forward_message")
        self.forwarded.append((chat_id, message_id, source_chat_id))
        await self._wait(self.send_delay)
        if self.send_error is not None:
            raise self.send_error
        source = self.store.get((source_chat_id, message_id))
        self._next_id += 1
        link = None if self.drop_forward_link else {"type": "FORWARD", "chat_id": source_chat_id, "message": source}
        kept = message(self._next_id, self.stored_sender or ME, "", link=link)
        kept["attaches"] = []
        if not self.lose_sent:
            self.store[(chat_id, kept["id"])] = kept
        return dict(kept)


class FakeConnection:
    def __init__(self, adapter, state="ready", generation=1):
        self.adapter_obj, self.state, self.generation = adapter, state, generation

    @property
    def adapter(self):
        return self.adapter_obj if self.state == "ready" else None

    def status(self):
        return {"state": self.state, "generation": self.generation, "account_id": ME, "since": 0}
