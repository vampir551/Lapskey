import unittest

from lapskey.active_window import ActiveWindow, app_variants, is_excluded


class ActiveWindowMatchTests(unittest.TestCase):
    def test_variants(self):
        self.assertIn("dota2", app_variants("Dota 2"))
        self.assertIn("firefox", app_variants("firefox.desktop"))
        self.assertIn("telegram", app_variants("org.telegram.desktop"))

    def test_excluded_matches_class_name_and_desktop(self):
        dota = ActiveWindow(resource_class="dota2", resource_name="dota2")
        self.assertTrue(is_excluded(dota, ["dota2"]))
        self.assertTrue(is_excluded(dota, ["Dota 2"]))
        self.assertTrue(is_excluded(dota, ["dota2.desktop"]))
        self.assertFalse(is_excluded(dota, ["firefox"]))

        telegram = ActiveWindow(
            resource_class="org.telegram.desktop",
            resource_name="telegram",
            desktop_file="org.telegram.desktop",
        )
        self.assertTrue(is_excluded(telegram, ["org.telegram.desktop"]))
        self.assertTrue(is_excluded(telegram, ["telegram"]))
        self.assertFalse(is_excluded(telegram, ["dota2"]))

        self.assertFalse(is_excluded(None, ["dota2"]))
        self.assertFalse(is_excluded(dota, []))


if __name__ == "__main__":
    unittest.main()
