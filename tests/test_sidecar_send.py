"""Requirements for sending through the sidecar: `prepare`, `send`, `cancel`, `outcome` (plan step 7).

What a user relies on:
- a draft names the chat the way a person knows it (a dialog by the other person) and quotes the
  message it answers, so the preview shows where the text goes; only whitelisted fields leave;
- the text sent is the text the person saw (PyMax formats markdown itself; formatting it twice
  would change it), and it is sent at most once per draft, even when asked twice at the same time;
- after sending, the sidecar reads the message back from MAX: sender, chat, id, text, formatting
  and the reply link must match, else `sent_unverified`; a send that may have reached MAX without
  an id is `unknown`; neither is ever repeated on its own;
- a draft is good for its own session, ten minutes, one connection: a new draft of the session,
  an expiry, a reconnect, a cancel, a sidecar restart all leave nothing that can be sent;
- when a send in this chat ended `unknown`/`sent_unverified` within a day, the draft says so;
- the journal holds states and ids, never a text.

MAX is the fake adapter of `_fake_max.py`; the journal is the real one in a temp dir.
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from _fake_max import ME, OTHER, PEER, SECRETS, FakeConnection, FakeMax, message
from _helpers import sidecar_module

send = sidecar_module("send")
journal_mod = sidecar_module("journal")
contract = sidecar_module("contract")

TEXT = "Привет, *Олег*! <b>&amp; `код` https://example.com/a?b=1 😀"


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


def run(coro):
    return asyncio.run(coro)


def no_secrets(test, answer):
    wire = json.dumps(answer, ensure_ascii=False)
    for s in SECRETS:
        test.assertNotIn(s, wire)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "journal.jsonl"
        self.max = FakeMax()
        self.conn = FakeConnection(self.max)
        self.clock = Clock()
        self.sender = self.new_sender()

    def tearDown(self):
        self.tmp.cleanup()

    def new_sender(self, timeout=2.0):
        return send.Sender(self.conn, journal_mod.Journal(self.path), clock=self.clock, timeout=timeout)

    def prepare(self, session="s1", chat_id=11, text=TEXT, **extra):
        return run(self.sender.prepare({"session_key": session, "chat_id": chat_id, "text": text, **extra}))

    def send(self, draft_id, session="s1"):
        return run(self.sender.send({"session_key": session, "draft_id": draft_id}))

    def states(self, key):
        lines = self.path.read_bytes().decode("utf-8").splitlines()
        return [r["state"] for r in map(json.loads, lines) if r["key"] == key]


class PrepareTest(Base):
    def test_a_draft_names_the_chat_and_quotes_the_message_it_answers(self):
        answer = self.prepare(reply_to=77)
        self.assertIs(answer["ok"], True)
        self.assertEqual(answer["status"], "draft_ready")
        self.assertRegex(answer["draft_id"], r"\A[0-9a-f]{16,}\Z", "at least 64 random bits")
        self.assertEqual(answer["chat"], {"chat_id": 11, "type": "DIALOG", "title": "Олег Петров",
                                          "participants": 2})
        self.assertEqual(answer["reply_to"]["id"], 77)
        self.assertEqual(answer["reply_to"]["sender_name"], "Олег Петров")
        self.assertTrue(answer["reply_to"]["text"].startswith("Когда созвонимся?"))
        self.assertIsNone(answer["warning"])
        self.assertEqual(self.max.sent, [], "a draft sends nothing")
        self.assertEqual(self.states(answer["draft_id"]), ["prepared"])
        self.assertNotIn("Привет", self.path.read_text(encoding="utf-8"), "no text in the journal")

    def test_a_group_keeps_its_title_and_the_chat_with_yourself_your_name(self):
        self.assertEqual(self.prepare(chat_id=12)["chat"]["title"], "Соседи")
        self.assertEqual(self.prepare(chat_id=13)["chat"]["title"], "Анна Смирнова")

    def test_a_long_quote_is_cut_and_marked(self):
        self.max.store[(11, 78)] = message(78, PEER, "я" * 1000)
        quote = self.prepare(reply_to=78)["reply_to"]["text"]
        self.assertLessEqual(len(quote), 121)
        self.assertTrue(quote.endswith("…"))

    def test_only_whitelisted_fields_leave_the_sidecar(self):
        answer = self.prepare(reply_to=77)
        self.assertLessEqual(set(answer), {"ok", "status", "draft_id", "expires_in", "chat", "reply_to",
                                           "warning"})
        self.assertLessEqual(set(answer["reply_to"]), {"id", "sender_name", "text"})
        # the quoted message has a phone number in its text: the quote is the person's own words,
        # shown to the person; everything else (user phone, URLs, tokens) must not leave
        answer["reply_to"]["text"] = ""
        no_secrets(self, answer)

    def test_wrong_arguments_are_refused_before_max_is_asked(self):
        good = {"session_key": "s1", "chat_id": 11, "text": "x"}
        for bad in ({**good, "session_key": ""}, {k: v for k, v in good.items() if k != "session_key"},
                    {**good, "chat_id": "11"}, {**good, "chat_id": True}, {**good, "text": ""},
                    {**good, "text": "  \n "}, {**good, "text": 5}, {**good, "reply_to": "77"},
                    {**good, "reply_to": False}):
            self.assertEqual(run(self.sender.prepare(bad))["status"], "invalid_arguments", bad)
        self.assertEqual(self.max.calls, [])
        self.assertFalse(self.path.exists())

    def test_an_unknown_chat_or_reply_gives_no_draft(self):
        self.assertEqual(self.prepare(chat_id=99)["status"], "chat_not_found")
        self.assertEqual(self.prepare(reply_to=999)["status"], "reply_not_found")
        self.assertFalse(self.path.exists(), "nothing was prepared")

    def test_a_connection_that_is_not_ready_is_reported_and_max_is_not_asked(self):
        for state in ("auth_required", "disconnected", "reconnecting", "starting"):
            self.conn.state = state
            answer = self.prepare()
            self.assertEqual((answer["ok"], answer["status"]), (False, state))
        self.assertEqual(self.max.calls, [])

    def test_a_silent_max_is_a_timeout_and_no_draft(self):
        self.max.delay = 5
        self.sender = self.new_sender(timeout=0.2)
        self.assertEqual(self.prepare()["status"], "max_timeout")
        self.assertFalse(self.path.exists())

    def test_a_new_draft_supersedes_the_previous_one_of_the_same_session_only(self):
        first = self.prepare(session="s1")["draft_id"]
        other = self.prepare(session="s2", chat_id=12)["draft_id"]
        latest = self.prepare(session="s1", text="второй")["draft_id"]
        self.assertEqual(self.send(first)["status"], "superseded")
        self.assertEqual(self.states(first), ["prepared", "superseded"])
        self.assertEqual(self.send(other, session="s2")["status"], "sent_verified")
        self.assertEqual(self.send(latest)["status"], "sent_verified")
        self.assertEqual([t for _, t, _ in self.max.sent], [TEXT, "второй"])

    def test_an_uncertain_send_in_this_chat_within_a_day_is_warned_about(self):
        now = self.clock.now
        lines = [{"key": "old1", "state": "unknown", "time": now - 3600, "chat_id": 11, "source": "tool"},
                 {"key": "old2", "state": "sent_unverified", "time": now - 3600, "chat_id": 12,
                  "max_message_id": 5, "source": "bridge"},
                 {"key": "old3", "state": "unknown", "time": now - 25 * 3600, "chat_id": 13, "source": "tool"},
                 {"key": "old4", "state": "sent_verified", "time": now - 60, "chat_id": 13,
                  "max_message_id": 6, "source": "tool"}]
        self.path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
        self.sender = self.new_sender()
        self.assertEqual(self.prepare(chat_id=11)["warning"], "recent_uncertain_send")
        self.assertEqual(self.prepare(chat_id=12)["warning"], "recent_uncertain_send")
        self.assertIsNone(self.prepare(chat_id=13)["warning"], "older than a day, or verified")


class SendTest(Base):
    def test_the_original_text_is_sent_once_and_verified(self):
        draft_id = self.prepare(reply_to=77)["draft_id"]
        answer = self.send(draft_id)
        self.assertEqual(answer["status"], "sent_verified")
        self.assertIs(answer["ok"], True)
        self.assertEqual(self.max.sent, [(11, TEXT, 77)], "the text the person saw, not a reformatted one")
        self.assertIsInstance(answer["message_id"], int)
        self.assertEqual(self.states(draft_id), ["prepared", "started", "sent", "sent_verified"])
        self.assertNotIn("Привет", self.path.read_text(encoding="utf-8"))
        again = self.send(draft_id)
        self.assertEqual((again["status"], again["message_id"]), ("sent_verified", answer["message_id"]))
        self.assertEqual(len(self.max.sent), 1, "a draft is sent at most once")

    def test_two_sends_at_the_same_time_are_one_send(self):
        draft_id = self.prepare()["draft_id"]
        self.max.send_delay = 0.1

        async def both():
            args = {"session_key": "s1", "draft_id": draft_id}
            return await asyncio.gather(self.sender.send(dict(args)), self.sender.send(dict(args)))

        answers = run(both())
        self.assertEqual(len(self.max.sent), 1)
        self.assertEqual(self.states(draft_id).count("started"), 1)
        self.assertIn("sent_verified", [a["status"] for a in answers])

    def test_a_message_that_does_not_read_back_the_same_is_unverified_and_never_repeated(self):
        cases = {"text": lambda m: setattr(m, "stored_text", "другое"),
                 "sender": lambda m: setattr(m, "stored_sender", OTHER),
                 "reply link": lambda m: setattr(m, "drop_reply_link", True),
                 "not found": lambda m: setattr(m, "lose_sent", True)}
        for name, spoil in cases.items():
            self.max = FakeMax()
            self.conn = FakeConnection(self.max)
            self.sender = self.new_sender()
            spoil(self.max)
            draft_id = self.prepare(reply_to=77)["draft_id"]
            answer = self.send(draft_id)
            self.assertEqual(answer["status"], "sent_unverified", name)
            self.assertIsInstance(answer["message_id"], int, name)
            self.assertEqual(self.send(draft_id)["status"], "sent_unverified", name)
            self.assertEqual(len(self.max.sent), 1, name)

    def test_the_formatting_is_part_of_the_check(self):
        for elements in ([], [{"type": "EMPHASIZED", "from_": 8, "length": 4, "attributes": None}],
                         [{"type": "STRONG", "from_": 8, "length": 3, "attributes": None}]):
            self.max = FakeMax()
            self.conn.adapter_obj = self.max
            self.max.stored_elements = elements  # the same clean text, other formatting
            draft_id = self.prepare(text=TEXT)["draft_id"]
            self.assertEqual(self.send(draft_id)["status"], "sent_unverified", elements)

    def test_a_send_that_may_have_reached_max_without_an_id_is_unknown_and_never_repeated(self):
        for error in (ConnectionError("lost"), TimeoutError(), RuntimeError("bad payload")):
            self.max = FakeMax()
            self.conn = FakeConnection(self.max)
            self.sender = self.new_sender()
            self.max.send_error = error
            draft_id = self.prepare()["draft_id"]
            answer = self.send(draft_id)
            self.assertEqual((answer["ok"], answer["status"]), (False, "unknown"), error)
            self.assertNotIn("message_id", answer)
            self.assertEqual(self.send(draft_id)["status"], "unknown")
            self.assertEqual(len(self.max.sent), 1)
            self.assertEqual(self.states(draft_id)[-2:], ["started", "unknown"])

    def test_a_silent_max_after_sending_is_unknown(self):
        self.sender = self.new_sender(timeout=0.2)
        draft_id = self.prepare()["draft_id"]
        self.max.send_delay = 5
        self.assertEqual(self.send(draft_id)["status"], "unknown")

    def test_an_explicit_refusal_of_max_is_failed_before_send(self):
        self.max.send_error = contract.NotSent()
        draft_id = self.prepare()["draft_id"]
        answer = self.send(draft_id)
        self.assertEqual((answer["ok"], answer["status"]), (False, "failed_before_send"))
        self.assertEqual(self.send(draft_id)["status"], "failed_before_send")
        self.assertEqual(len(self.max.sent), 1)

    def test_another_session_or_an_unknown_draft_cannot_send(self):
        draft_id = self.prepare()["draft_id"]
        self.assertEqual(self.send(draft_id, session="s2")["status"], "draft_unknown")
        self.assertEqual(self.send("0" * 16)["status"], "draft_unknown")
        for bad in ({"session_key": "s1"}, {"session_key": "s1", "draft_id": 5}, {"draft_id": draft_id}):
            self.assertEqual(run(self.sender.send(bad))["status"], "invalid_arguments", bad)
        self.assertEqual(self.max.sent, [])

    def test_an_expired_draft_is_not_sent(self):
        draft_id = self.prepare()["draft_id"]
        self.clock.now += send.DRAFT_TTL + 1
        self.assertEqual(self.send(draft_id)["status"], "draft_expired")
        self.assertEqual(self.states(draft_id), ["prepared", "expired"])
        self.assertEqual(self.max.sent, [])

    def test_a_draft_of_an_earlier_connection_is_not_sent(self):
        draft_id = self.prepare()["draft_id"]
        self.conn.state = "reconnecting"
        refused = self.send(draft_id)
        self.assertEqual((refused["ok"], refused["status"]), (False, "reconnecting"))
        self.assertIn("nothing was sent", refused["hint"])
        self.conn.state, self.conn.generation = "ready", 2
        self.assertEqual(self.send(draft_id)["status"], "draft_stale")
        self.assertEqual(self.max.sent, [])

    def test_a_cancelled_draft_is_not_sent(self):
        draft_id = self.prepare()["draft_id"]
        answer = run(self.sender.cancel({"session_key": "s1", "draft_id": draft_id, "reason": "preview_failed"}))
        self.assertEqual(answer["status"], "cancelled")
        self.assertEqual(self.send(draft_id)["status"], "cancelled")
        self.assertEqual(self.states(draft_id), ["prepared", "cancelled"])
        self.assertEqual(self.max.sent, [])

    def test_after_a_sidecar_restart_no_draft_can_be_sent_and_the_outcome_stays_readable(self):
        sent = self.prepare()["draft_id"]
        self.send(sent)
        waiting = self.prepare(session="s2")["draft_id"]
        journal = journal_mod.Journal(self.path)
        journal.recover()
        self.sender = send.Sender(self.conn, journal, clock=self.clock)
        self.assertEqual(self.send(waiting, session="s2")["status"], "draft_unknown")
        self.assertEqual(run(self.sender.outcome({"draft_id": sent}))["draft"]["state"], "sent_verified")
        self.assertEqual(run(self.sender.outcome({"draft_id": waiting}))["draft"]["state"], "expired")
        self.assertEqual(run(self.sender.outcome({"draft_id": "f" * 16}))["status"], "draft_unknown")
        self.assertEqual(len(self.max.sent), 1)

    def test_a_stop_in_the_middle_of_a_send_reads_as_unknown_after_the_restart(self):
        draft_id = self.prepare()["draft_id"]
        self.max.send_delay = 5

        async def stopped_mid_send():
            task = asyncio.create_task(self.sender.send({"session_key": "s1", "draft_id": draft_id}))
            await asyncio.sleep(0.05)
            task.cancel()  # what the sidecar's stop (or a kill) does to a send in flight
            await asyncio.gather(task, return_exceptions=True)

        run(stopped_mid_send())
        self.assertEqual(self.states(draft_id), ["prepared", "started"])
        journal = journal_mod.Journal(self.path)
        journal.recover()
        self.sender = send.Sender(self.conn, journal, clock=self.clock)
        self.assertEqual(run(self.sender.outcome({"draft_id": draft_id}))["draft"]["state"], "unknown")
        self.assertEqual(len(self.max.sent), 1)


if __name__ == "__main__":
    unittest.main()
