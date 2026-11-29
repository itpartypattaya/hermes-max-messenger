"""Requirements for the wire protocol between the plugin and the sidecar (plan step 4).

What a user relies on:
- a plugin and a sidecar of different versions never half-understand each other: the sidecar
  answers `sidecar_incompatible` with its own version and does nothing;
- a request that waited too long (the caller already gave up) is never executed later: a send the
  agent was told "timed out" must not go out a minute afterwards;
- garbage, oversize or truncated input is refused, it never crashes the sidecar;
- a failing operation reports a code, never the exception text (it may carry a token or a message).
"""
import asyncio
import json
import unittest

from _helpers import sidecar_module

protocol = sidecar_module("protocol")

NOW = 1_700_000_000.0


def req(op="echo", args=None, *, deadline=NOW + 5, proto=None, rid="r1"):
    return {"proto": protocol.PROTO if proto is None else proto, "id": rid, "op": op,
            "deadline": deadline, "args": args or {}}


class Recorder:
    def __init__(self):
        self.calls = []

    async def echo(self, args):
        self.calls.append(args)
        return {"status": "echoed", "value": args.get("value")}

    async def boom(self, args):
        self.calls.append(args)
        raise RuntimeError("token=SECRET-TOKEN-123 text=Привет")


def dispatcher(rec):
    return protocol.Dispatcher({"echo": rec.echo, "boom": rec.boom}, clock=lambda: NOW)


def handle(d, request):
    return asyncio.run(d.handle(request))


class FramingTest(unittest.TestCase):
    def test_a_message_survives_the_wire_unchanged(self):
        message = {"text": "Привет 😀 <b>&amp; `x` \"q\"\n2-я строка", "n": 7}
        line = protocol.encode(message)
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line.count(b"\n"), 1, "one message is exactly one line")
        self.assertEqual(protocol.decode(line), message)

    def test_a_line_over_64_kb_is_refused_on_both_ends(self):
        self.assertEqual(protocol.MAX_LINE, 64 * 1024)
        with self.assertRaises(protocol.TooLarge):
            protocol.encode({"text": "a" * protocol.MAX_LINE})
        with self.assertRaises(protocol.BadRequest):
            protocol.decode(b'{"text": "' + b"a" * protocol.MAX_LINE + b'"}\n')

    def test_garbage_is_a_bad_request_not_a_crash(self):
        for line in (b"", b"\n", b"not json\n", b"[1, 2]\n", b'"text"\n', b'{"op": "echo", "id": "r\n',
                     b"\xff\xfe{}\n"):
            with self.assertRaises(protocol.BadRequest, msg=line):
                protocol.decode(line)

    def test_a_new_request_carries_version_id_and_absolute_deadline(self):
        first = protocol.request("echo", {"value": 1}, timeout=3.0, clock=lambda: NOW)
        second = protocol.request("echo", {"value": 1}, timeout=3.0, clock=lambda: NOW)
        self.assertEqual(first["proto"], protocol.PROTO)
        self.assertEqual(first["op"], "echo")
        self.assertEqual(first["args"], {"value": 1})
        self.assertEqual(first["deadline"], NOW + 3.0)
        self.assertNotEqual(first["id"], second["id"])


class DispatcherTest(unittest.TestCase):
    def test_a_request_is_executed_and_answered_with_its_id(self):
        rec = Recorder()
        resp = handle(dispatcher(rec), req(args={"value": 5}, rid="abc"))
        self.assertEqual(resp["id"], "abc")
        self.assertIs(resp["ok"], True)
        self.assertEqual(resp["status"], "echoed")
        self.assertEqual(resp["value"], 5)
        self.assertEqual(resp["proto"], protocol.PROTO)
        self.assertEqual(rec.calls, [{"value": 5}])

    def test_another_protocol_version_is_refused_without_executing(self):
        rec = Recorder()
        for proto in (protocol.PROTO + 1, 0, "1", None):
            request = req()
            request["proto"] = proto
            resp = handle(dispatcher(rec), request)
            self.assertIs(resp["ok"], False, proto)
            self.assertEqual(resp["status"], "sidecar_incompatible", proto)
            self.assertEqual(resp["proto"], protocol.PROTO, proto)
        self.assertEqual(rec.calls, [])

    def test_a_request_past_its_deadline_is_never_executed(self):
        rec = Recorder()
        resp = handle(dispatcher(rec), req(deadline=NOW - 0.001))
        self.assertEqual(resp["status"], "expired")
        self.assertIs(resp["ok"], False)
        self.assertEqual(rec.calls, [])

    def test_a_request_without_a_deadline_is_refused(self):
        rec = Recorder()
        for deadline in (None, "soon", True):
            request = req()
            request["deadline"] = deadline
            self.assertEqual(handle(dispatcher(rec), request)["status"], "bad_request", deadline)
        request = req()
        del request["deadline"]
        self.assertEqual(handle(dispatcher(rec), request)["status"], "bad_request")
        self.assertEqual(rec.calls, [])

    def test_missing_fields_and_unknown_operations_are_refused(self):
        rec = Recorder()
        for field in ("op", "id", "args"):
            request = req()
            del request[field]
            self.assertEqual(handle(dispatcher(rec), request)["status"], "bad_request", field)
        bad_args = req()
        bad_args["args"] = ["value"]
        self.assertEqual(handle(dispatcher(rec), bad_args)["status"], "bad_request")
        self.assertEqual(handle(dispatcher(rec), req(op="drop_database"))["status"], "unknown_op")
        self.assertEqual(rec.calls, [])

    def test_a_failing_operation_reports_a_code_without_the_exception_text(self):
        rec = Recorder()
        resp = handle(dispatcher(rec), req(op="boom"))
        self.assertIs(resp["ok"], False)
        self.assertEqual(resp["status"], "internal_error")
        wire = json.dumps(resp, ensure_ascii=False)
        self.assertNotIn("SECRET-TOKEN-123", wire)
        self.assertNotIn("Привет", wire)

    def test_ping_is_built_in(self):
        resp = handle(protocol.Dispatcher({}, clock=lambda: NOW), req(op="ping"))
        self.assertIs(resp["ok"], True)
        self.assertEqual(resp["status"], "pong")
        self.assertIsInstance(resp["pid"], int)


if __name__ == "__main__":
    unittest.main()
