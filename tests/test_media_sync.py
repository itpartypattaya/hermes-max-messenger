"""Requirements for the plugin side of photos and files in the bridge (0.6.0).

What the owner relies on:
- real attachments are off unless `bridge.media.enabled` is a real true: the plugin is public, and with
  them on, files of other people land in the cloud of Telegram (and, in the group layout, before every
  member of the group); an update never turns them on by itself;
- the size limit is `max_mb`: 20 unless a whole number from 1 to 50 is given (a bot uploads up to 50 MB);
- the sidecar gets `media: {"max_bytes": ...}` with the bridge settings in either layout, nothing about
  media when it is off.
"""
import unittest

from _helpers import plugin_module
from test_bridge_sync import Calls, config, make_sync

bridge = plugin_module("bridge")

MB = 1024 * 1024


class SettingsTest(unittest.TestCase):
    def test_off_unless_a_real_true(self):
        for node in (None, {}, {"enabled": "true"}, {"enabled": 1}, "on", True):
            self.assertIsNone(bridge.settings(config(media=node))["media"], node)
        self.assertIsNone(bridge.settings(config())["media"], "off when the owner never set it")
        self.assertEqual(bridge.settings(config(media={"enabled": True}))["media"], {"max_mb": 20})

    def test_the_size_limit(self):
        for good in (1, 7, 50):
            self.assertEqual(bridge.settings(config(media={"enabled": True, "max_mb": good}))["media"],
                             {"max_mb": good})
        for bad in (0, -5, 51, 500, "20", 1.5, True, None):
            self.assertEqual(bridge.settings(config(media={"enabled": True, "max_mb": bad}))["media"],
                             {"max_mb": 20}, bad)


class SyncTest(unittest.TestCase):
    def test_the_sidecar_gets_the_limit_in_bytes(self):
        for over in ({}, {"chat_id": "900100200", "thread_id": ""}):  # a group topic, a direct chat
            calls = Calls()
            make_sync(get_config=config(media={"enabled": True, "max_mb": 5}, **over), calls=calls).run()
            op, args, _ = calls.made[0]
            self.assertEqual(args["media"], {"max_bytes": 5 * MB}, op)

    def test_off_sends_nothing_about_it(self):
        calls = Calls()
        make_sync(get_config=config(media={"enabled": False, "max_mb": 5}), calls=calls).run()
        self.assertNotIn("media", calls.made[0][1])


if __name__ == "__main__":
    unittest.main()
