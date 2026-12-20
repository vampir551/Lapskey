import tempfile
import unittest
from pathlib import Path

from lapskey.active_window import (
    ActiveWindow,
    app_variants,
    build_app_choices,
    installed_apps,
    is_excluded,
    running_apps,
)


class ActiveWindowMatchTests(unittest.TestCase):
    def test_variants(self):
        self.assertIn("dota2", app_variants("Dota 2"))
        self.assertIn("firefox", app_variants("firefox.desktop"))
        self.assertIn("telegram", app_variants("org.telegram.desktop"))

    def test_installed_apps_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "dota2.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Dota 2\n"
                "Name[ru]=Дота 2\n"
                "Exec=dota2 %u\n"
                "StartupWMClass=dota2\n"
                "\n"
                "[Desktop Action New]\n"
                "Name=Ignored action\n"
                "Exec=other\n",
                encoding="utf-8",
            )
            (directory / "hidden.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Hidden\nNoDisplay=true\n",
                encoding="utf-8",
            )
            entries = installed_apps([directory])
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.name, "Дота 2")
        self.assertIn("dota2", entry.patterns)
        self.assertTrue(is_excluded(ActiveWindow(resource_class="dota2"), entry.patterns))

    def test_running_and_choices(self):
        windows = [
            {
                "resource_class": "dota2",
                "resource_name": "dota2",
                "desktop_file": "",
                "pid": 1,
                "caption": "Dota 2",
                "identifiers": ["dota2"],
            },
            {
                "resource_class": "dota2",
                "resource_name": "dota2",
                "desktop_file": "",
                "pid": 2,
                "caption": "Dota 2 second window",
                "identifiers": ["dota2"],
            },
            {
                "resource_class": "lapskey",
                "resource_name": "lapskey",
                "desktop_file": "",
                "pid": 3,
                "caption": "LapSKey",
                "identifiers": ["lapskey"],
            },
        ]
        running = running_apps(windows)
        self.assertEqual([entry.patterns for entry in running], [("dota2",)])

        installed = installed_apps([])
        choices = build_app_choices(running, installed, ["dota2", "custom-app"])
        patterns = [pattern for entry in choices for pattern in entry.patterns]
        self.assertIn("dota2", patterns)
        self.assertIn("custom-app", patterns)
        self.assertTrue(any(entry.source == "custom" for entry in choices))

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
