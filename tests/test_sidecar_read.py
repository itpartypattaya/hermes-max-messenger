"""Requirements for reading MAX through the sidecar: `me`, `chats`, `history` (plan step 6).

What a user relies on:
- the agent gets chats and messages newest first, a bounded answer (≤ 48 KB) with a cursor to read
  further back, and an honest flag when the answer was cut;
- paging never repeats a message: the server returns the message at the cursor time again;
- only whitelisted fields leave the sidecar: no phone numbers, URLs, tokens or invite links, even
  though PyMax objects carry them;
- a dialog is named by the other person (MAX gives dialogs no title);
- when the connection is not ready, or arguments are wrong, MAX is not asked at all.

MAX is a fake adapter returning what the PyMax 2.5.0 adapter returns: `model_dump()` of its objects
(seen live 29-30.11.2026: history oldest first and inclusive of `from_time`, no `chat_id` in history
messages, dialogs without a title, attachments with `url` and `token`).
"""
import asyncio
import json
import unittest

from _helpers import sidecar_module

read = sidecar_module("read")

ME = 1001
PEER = 2002
GROUP_MEMBER = 3003
SECRETS = ("+79991234567", "79991234567", "https://", "SECRET-TOKEN", "join/abc")


def user(uid, first, last=None):
    return {"id": uid, "names": [{"name": f"{first} {last}" if last else first, "first_name": first,
                                  "last_name": last, "type": "ONEME"}],
            "phone": 79991234567, "base_url": "https://i.example/u.jpg", "link": "https://max.example/u"}


def message(mid, t, sender, text="", attaches=(), link=None):
    return {"id": mid, "chat_id": None, "sender": sender, "text": text, "time": t, "type": "USER",
            "attaches": [{"type": a, "url": "https://cdn.example/f", "token": "SECRET-TOKEN"} for a in attaches],
            "elements": [], "link": link, "status": None, "options": None}


def chat(cid, kind, t, participants, title=None, unread=0):
    return {"id": cid, "type": kind, "title": title, "participants": {p: 0 for p in participants},
            "participants_count": len(participants), "last_event_time": t, "new_messages": unread,
            "link": "https://max.example/join/abc", "base_icon_url": "https://i.example/c.jpg",
            "owner": ME, "last_message": message(1, t, PEER, "Привет +79991234567")}


class FakeAdapter:
    def __init__(self, chats=(), history=None, users=(), delay=0.0):
        self._chats = list(chats)
        self._history = history or {}
        self._users = {u["id"]: u for u in users}
        self.delay = delay
        self.calls = []

    def me(self):
        return user(ME, "Анна", "Смирнова")

    async def fetch_chats(self, marker=None):
        self.calls.append(("fetch_chats", marker))
        await asyncio.sleep(self.delay)
        page = sorted(self._chats, key=lambda c: -c["last_event_time"])
        return [c for c in page if marker is None or c["last_event_time"] < marker]

    async def fetch_history(self, chat_id, from_time=None, backward=30):
        self.calls.append(("fetch_history", chat_id, from_time, backward))
        await asyncio.sleep(self.delay)
        msgs = sorted(self._history.get(chat_id, []), key=lambda m: m["time"])
        if from_time is not None:
            msgs = [m for m in msgs if m["time"] <= from_time]  # inclusive, like the server
        return msgs[-backward:]  # oldest first, like PyMax

    async def users(self, ids):
        self.calls.append(("users", tuple(ids)))
        return [self._users[i] for i in ids if i in self._users]


class FakeConnection:
    def __init__(self, adapter, state="ready"):
        self.adapter_obj, self.state = adapter, state

    @property
    def adapter(self):
        return self.adapter_obj if self.state == "ready" else None

    def status(self):
        return {"state": self.state, "generation": 1, "account_id": ME, "since": 0}


def run(reader, op, args):
    return asyncio.run(getattr(reader, op)(args))


def no_secrets(test, answer):
    wire = json.dumps(answer, ensure_ascii=False)
    for s in SECRETS:
        test.assertNotIn(s, wire)


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.msgs = [message(100 + i, 1_700_000_000_000 + i * 1000, PEER if i % 2 else ME, f"m{i}")
                     for i in range(10)]
        self.adapter = FakeAdapter(history={7: self.msgs}, users=[user(PEER, "Олег")])
        self.reader = read.Reader(FakeConnection(self.adapter), batch=4)

    def test_newest_first_with_the_chat_id_of_the_request(self):
        answer = run(self.reader, "history", {"chat_id": 7})
        self.assertIs(answer["ok"], True)
        got = answer["messages"]
        self.assertEqual([m["id"] for m in got], [109, 108, 107, 106])
        self.assertEqual(answer["chat_id"], 7)
        self.assertEqual(got[0]["text"], "m9")
        self.assertEqual((got[0]["from_me"], got[0]["sender_name"]), (False, "Олег"))
        self.assertEqual((got[1]["from_me"], got[1]["sender_name"]), (True, "Анна Смирнова"),
                         "own messages carry the name of the account profile")

    def test_paging_back_never_repeats_or_skips_a_message(self):
        seen, args = [], {"chat_id": 7}
        for _ in range(10):
            answer = run(self.reader, "history", args)
            seen += [m["id"] for m in answer["messages"]]
            if answer["next_before_ms"] is None:
                break
            self.assertIs(answer["incomplete"], True)
            args = {"chat_id": 7, "before_ms": answer["next_before_ms"]}
        self.assertEqual(seen, list(range(109, 99, -1)))
        self.assertIs(answer["incomplete"], False, "the beginning of the chat is reached")

    def test_only_whitelisted_fields_leave_the_sidecar(self):
        self.msgs.append(message(200, 1_800_000_000_000, PEER, "фото", attaches=["PHOTO", "FILE"],
                                 link={"type": "REPLY", "chat_id": 7, "message": message(105, 1, ME, "x")}))
        newest = run(self.reader, "history", {"chat_id": 7})["messages"][0]
        self.assertLessEqual(set(newest), {"id", "time", "from_me", "sender_id", "sender_name", "text",
                                           "attachments", "reply_to", "text_truncated"})
        self.assertEqual(newest["attachments"], ["PHOTO", "FILE"])
        self.assertEqual(newest["reply_to"], 105)
        no_secrets(self, newest)

    def test_the_answer_stays_within_48_kb_and_says_it_was_cut(self):
        big = [message(i, 1_700_000_000_000 + i, PEER, "я" * 6000) for i in range(30)]
        reader = read.Reader(FakeConnection(FakeAdapter(history={7: big}, users=[user(PEER, "Олег")])))
        answer = run(reader, "history", {"chat_id": 7})
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode("utf-8")), 48 * 1024)
        self.assertIs(answer["incomplete"], True)
        oldest = answer["messages"][-1]
        self.assertEqual(answer["next_before_ms"], oldest["time"])
        self.assertGreater(len(answer["messages"]), 1)

    def test_a_forwarded_message_shows_its_text_and_attachments_in_the_order_max_download_counts(self):
        # 0.7.0: `max_download` counts the attachments of the message, then those of the message it forwards;
        # a CV forwarded by a colleague must be visible and downloadable by its position here.
        inner = message(55, 1, GROUP_MEMBER, "Резюме во вложении", attaches=["FILE", "PHOTO"])
        self.msgs.append(message(200, 1_800_000_000_000, PEER, "", attaches=["PHOTO"],
                                 link={"type": "FORWARD", "chat_id": 99, "message": inner}))
        newest = run(self.reader, "history", {"chat_id": 7})["messages"][0]
        self.assertIs(newest["forwarded"], True)
        self.assertEqual(newest["text"], "Резюме во вложении")
        self.assertEqual(newest["attachments"], ["PHOTO", "FILE", "PHOTO"])
        self.assertLessEqual(set(newest), {"id", "time", "from_me", "sender_id", "sender_name", "text",
                                           "attachments", "reply_to", "text_truncated", "forwarded"})
        no_secrets(self, newest)

    def test_one_huge_message_is_cut_and_marked(self):
        huge = [message(1, 1_700_000_000_000, PEER, "ж" * 60_000)]
        reader = read.Reader(FakeConnection(FakeAdapter(history={7: huge}, users=[user(PEER, "Олег")])))
        answer = run(reader, "history", {"chat_id": 7})
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode("utf-8")), 48 * 1024)
        self.assertIs(answer["messages"][0]["text_truncated"], True)
        self.assertIs(answer["incomplete"], True)


class ChatsTest(unittest.TestCase):
    def setUp(self):
        self.adapter = FakeAdapter(
            chats=[chat(11, "DIALOG", 1_700_000_003_000, [ME, PEER], unread=2),
                   chat(12, "CHAT", 1_700_000_005_000, [ME, PEER, GROUP_MEMBER], title="Соседи"),
                   chat(13, "DIALOG", 1_700_000_001_000, [ME]),
                   chat(14, "CHANNEL", 1_700_000_004_000, [ME], title="Новости")],
            users=[user(PEER, "Олег", "Петров"), user(ME, "Анна", "Смирнова")])
        self.reader = read.Reader(FakeConnection(self.adapter))

    def test_newest_first_and_a_dialog_is_named_by_the_other_person(self):
        answer = run(self.reader, "chats", {})
        got = answer["chats"]
        self.assertEqual([c["chat_id"] for c in got], [12, 14, 11, 13])
        dialog = got[2]
        self.assertEqual((dialog["type"], dialog["title"], dialog["peer_id"], dialog["unread"]),
                         ("DIALOG", "Олег Петров", PEER, 2))
        self.assertEqual(got[3]["title"], "Анна Смирнова", "the chat with yourself (saved messages)")
        self.assertEqual(got[0]["title"], "Соседи")

    def test_only_whitelisted_fields_leave_the_sidecar(self):
        answer = run(self.reader, "chats", {})
        for c in answer["chats"]:
            self.assertLessEqual(set(c), {"chat_id", "type", "title", "peer_id", "participants",
                                          "last_message_ms", "unread"})
        no_secrets(self, answer)

    def test_a_cursor_reads_older_chats_and_an_empty_page_ends_it(self):
        first = run(self.reader, "chats", {})
        self.assertEqual(first["next_before_ms"], 1_700_000_001_000)
        older = run(self.reader, "chats", {"before_ms": first["next_before_ms"]})
        self.assertEqual(older["chats"], [])
        self.assertIsNone(older["next_before_ms"])
        self.assertEqual(self.adapter.calls[-1], ("fetch_chats", 1_700_000_001_000))

    def test_the_answer_stays_within_48_kb(self):
        many = [chat(i, "CHAT", 1_700_000_000_000 + i, [ME], title="Т" * 900) for i in range(200)]
        reader = read.Reader(FakeConnection(FakeAdapter(chats=many)))
        answer = run(reader, "chats", {})
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode("utf-8")), 48 * 1024)
        self.assertIs(answer["incomplete"], True)
        self.assertEqual(answer["next_before_ms"], answer["chats"][-1]["last_message_ms"])


class GuardsTest(unittest.TestCase):
    def test_me_is_the_account_id_and_name_only(self):
        answer = run(read.Reader(FakeConnection(FakeAdapter())), "me", {})
        self.assertEqual(answer["account"], {"id": ME, "name": "Анна Смирнова"})
        no_secrets(self, answer)

    def test_a_connection_that_is_not_ready_is_reported_and_max_is_not_asked(self):
        adapter = FakeAdapter(chats=[chat(11, "DIALOG", 1, [ME, PEER])])
        for state in ("auth_required", "disconnected", "reconnecting", "starting"):
            reader = read.Reader(FakeConnection(adapter, state=state))
            for op, args in (("me", {}), ("chats", {}), ("history", {"chat_id": 11})):
                answer = run(reader, op, args)
                self.assertIs(answer["ok"], False, (state, op))
                self.assertEqual(answer["status"], state, op)
        self.assertEqual(adapter.calls, [])

    def test_wrong_arguments_are_refused_before_max_is_asked(self):
        adapter = FakeAdapter()
        reader = read.Reader(FakeConnection(adapter))
        for args in ({}, {"chat_id": "7"}, {"chat_id": True}, {"chat_id": 7, "before_ms": -1},
                     {"chat_id": 7, "before_ms": "yesterday"}, {"chat_id": 7, "before_ms": 1.5}):
            self.assertEqual(run(reader, "history", args)["status"], "invalid_arguments", args)
        for args in ({"before_ms": -5}, {"before_ms": "x"}):
            self.assertEqual(run(reader, "chats", args)["status"], "invalid_arguments", args)
        self.assertEqual(adapter.calls, [])

    def test_a_silent_max_is_a_timeout_not_a_hang(self):
        adapter = FakeAdapter(chats=[chat(1, "CHAT", 1, [ME], "x")], history={1: [message(5, 1, PEER)]}, delay=5)
        reader = read.Reader(FakeConnection(adapter), timeout=0.2)
        for op, args in (("chats", {}), ("history", {"chat_id": 1})):
            answer = run(reader, op, args)
            self.assertEqual(answer["status"], "max_timeout", op)
            self.assertIs(answer["ok"], False, op)


if __name__ == "__main__":
    unittest.main()
