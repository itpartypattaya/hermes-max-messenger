"""Requirements for the sidecar log (stderr, which systemd keeps in its journal) (plan step 4).

What a user relies on: the journal of the server never gets a message text, a name, a phone number,
a token or a URL from the sidecar, whatever the libraries under it decide to log. Libraries (PyMax,
websockets, aiohttp) are reduced to their logger name, level and exception type; only the sidecar's
own loggers, which log codes and ids, keep their message.
"""
import io
import json
import logging
import unittest

from _helpers import sidecar_module

log = sidecar_module("log")

SECRET = "token=abc.DEF-123 +79991234567 https://max.example/join/xyz Привет, Маша"


class SidecarLogTest(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.addCleanup(log.reset)
        log.configure(self.stream)

    def lines(self):
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]

    def test_a_library_record_keeps_no_text_or_arguments(self):
        lib = logging.getLogger("pymax.connection")
        lib.warning("frame %s from %s", SECRET, SECRET)
        try:
            raise ValueError(SECRET)
        except ValueError:
            logging.getLogger("websockets.client").error("failed: " + SECRET, exc_info=True)
        out = self.stream.getvalue()
        for part in ("abc.DEF-123", "79991234567", "max.example", "Привет", "Маша"):
            self.assertNotIn(part, out)
        records = self.lines()
        self.assertEqual([r["logger"] for r in records], ["pymax.connection", "websockets.client"])
        self.assertEqual(records[0]["level"], "WARNING")
        self.assertEqual(records[1]["error_type"], "ValueError")

    def test_library_chatter_below_warning_is_not_logged(self):
        logging.getLogger("pymax").info("connected to %s", SECRET)
        logging.getLogger("pymax.dispatch").debug("payload %s", SECRET)
        self.assertEqual(self.stream.getvalue(), "")

    def test_the_sidecars_own_codes_are_kept(self):
        logging.getLogger("max_messenger.sidecar.session").warning("connect failed: %s", "TimeoutError")
        record = self.lines()[0]
        self.assertEqual(record["message"], "connect failed: TimeoutError")
        self.assertEqual(record["logger"], "max_messenger.sidecar.session")


if __name__ == "__main__":
    unittest.main()
