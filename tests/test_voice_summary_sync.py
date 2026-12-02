"""Requirements for the plugin side of voice summaries (plan 2026-12-01-max-voice-summary v2).

What the owner relies on:
- summaries are off unless `bridge.voice_summary.enabled` is a real true; the length from which a voice
  message gets one is `min_seconds` (60 unless a positive whole number is given);
- the sidecar gets, with the bridge settings, where `hermes` is and the Hermes home of the gateway, so
  the short Hermes process uses this profile's speech-to-text, model and keys, not whatever profile
  happens to be active (an install may have other profiles, each with its own keys);
- `hermes` is the path the owner set, else the one on PATH, else `~/.local/bin/hermes`; a path the
  owner set that is not a file, or no `hermes` at all, turns summaries off and says so in the log.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers import plugin_module
from test_bridge_sync import TG_CHAT, TOKEN, Calls, config, make_sync

bridge = plugin_module("bridge")

HERMES, HOME = "/home/u/.local/bin/hermes", "/home/u/.hermes"


def sync_with(get_config, calls, found=HERMES, home=HOME, log=None):
    s = make_sync(get_config=get_config, calls=calls)
    s._find_hermes = lambda override: found
    s._get_home = lambda: home
    if log is not None:
        s._log = log
    return s


class SettingsTest(unittest.TestCase):
    def test_off_unless_a_real_true(self):
        for node in (None, {}, {"enabled": "true"}, {"enabled": 1}, "on"):
            self.assertIsNone(bridge.settings(config(voice_summary=node))["voice_summary"], node)
        on = bridge.settings(config(voice_summary={"enabled": True}))["voice_summary"]
        self.assertEqual(on, {"min_seconds": 60, "hermes": None})

    def test_min_seconds_and_the_hermes_path(self):
        node = {"enabled": True, "min_seconds": 90, "hermes": " /opt/hermes "}
        self.assertEqual(bridge.settings(config(voice_summary=node))["voice_summary"],
                         {"min_seconds": 90, "hermes": "/opt/hermes"})
        for bad in (0, -5, "90", 1.5, True):
            node = {"enabled": True, "min_seconds": bad}
            self.assertEqual(bridge.settings(config(voice_summary=node))["voice_summary"]["min_seconds"], 60, bad)


class SyncTest(unittest.TestCase):
    def test_the_sidecar_gets_where_hermes_is_and_the_gateways_home(self):
        calls = Calls()
        sync_with(config(voice_summary={"enabled": True}), calls).run()
        args = calls.made[0][1]
        self.assertEqual(args["voice_summary"], {"min_seconds": 60, "hermes": HERMES, "hermes_home": HOME})
        self.assertEqual(args["token"], TOKEN)

    def test_off_sends_nothing_about_it(self):
        calls = Calls()
        sync_with(config(), calls).run()
        self.assertNotIn("voice_summary", calls.made[0][1])
        calls = Calls()
        sync_with(config(enabled=False, voice_summary={"enabled": True}), calls).run()
        self.assertEqual(calls.made[0][1], {"enabled": False})

    def test_no_hermes_or_no_home_turns_it_off_and_says_so(self):
        for found, home in ((None, HOME), (HERMES, None)):
            calls, logged = Calls(), []
            sync_with(config(voice_summary={"enabled": True}), calls, found=found, home=home,
                      log=lambda event, **fields: logged.append((event, fields))).run()
            self.assertNotIn("voice_summary", calls.made[0][1])
            self.assertEqual(calls.made[0][1]["chat_id"], TG_CHAT, "the bridge itself still goes on")
            self.assertIn(("voice_summary", {"status": "hermes_not_found"}), logged)


class FindHermesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.file = self.dir / "hermes"
        self.file.write_text("#!/bin/sh\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_owners_path_wins_and_must_be_a_file(self):
        with mock.patch("shutil.which", return_value="/usr/bin/hermes"):
            self.assertEqual(bridge.find_hermes(str(self.file)), str(self.file))
            self.assertIsNone(bridge.find_hermes(str(self.dir / "missing")))

    def test_then_path_then_the_installers_place(self):
        with mock.patch("shutil.which", return_value=str(self.file)):
            self.assertEqual(bridge.find_hermes(None), str(self.file))
        home = self.dir / "home"
        (home / ".local" / "bin").mkdir(parents=True)
        with mock.patch("shutil.which", return_value=None), mock.patch.object(Path, "home", return_value=home):
            self.assertIsNone(bridge.find_hermes(None))
            (home / ".local" / "bin" / "hermes").write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(bridge.find_hermes(None), str(home / ".local" / "bin" / "hermes"))


if __name__ == "__main__":
    unittest.main()
