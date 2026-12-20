import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lapskey.detect import Detector, read_user_words
from lapskey import mapping


class DetectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # auto_detect=False keeps the test independent from installed hunspell
        # dictionaries; the built-in mini dictionary must be enough here.
        cls.detector = Detector(auto_detect=False, load_user_words=False)

    def convert(self, text, force=False):
        return self.detector.convert_text(text, threshold=1.5, force=force)

    def test_typical_layout_errors(self):
        cases = {
            "ghbdtn": "привет",
            "зштп": "ping",
            "руддщ": "hello",
            "nfr": "так",
            "ytn": "нет",
            "lf": "да",
            "ghbdtn vbh": "привет мир",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                self.assertEqual(self.convert(original).converted, expected)

    def test_correct_text_is_not_touched(self):
        for text in ("привет", "hello", "привет мир", "hello world", "the", "я", "и"):
            with self.subTest(text=text):
                self.assertFalse(self.convert(text).changed)

    def test_punctuation_survives(self):
        # A trailing comma/dot would become a letter (б/ю), so it is kept.
        self.assertEqual(self.convert("ghbdtn,").converted, "привет,")
        self.assertEqual(self.convert("ghbdtn.").converted, "привет.")
        self.assertEqual(self.convert("ghbdtn!").converted, "привет!")
        # ? -> , is punctuation to punctuation: a user typing ? with the US
        # layout means the Russian comma (Shift+/).
        self.assertEqual(self.convert("ghbdtn vbh, rfr ltkf?").converted,
                         "привет мир, как дела,")

    def test_punctuation_only_with_active_layout(self):
        self.assertEqual(
            self.detector.convert_text("?", source_lang="en").converted, ","
        )
        self.assertEqual(
            self.detector.convert_text(",", source_lang="ru").converted, "?"
        )
        # A period would become the letter "ю"; leave it alone.
        self.assertFalse(
            self.detector.convert_text(".", source_lang="en").changed
        )

    def test_punctuation_as_russian_letter(self):
        # "без" typed with the US layout is ",tp" (the comma key is "б")
        self.assertEqual(self.convert(",tp").converted, "без")
        self.assertEqual(self.convert("'rhfy").converted, "экран")

    def test_case_is_preserved(self):
        self.assertEqual(self.convert("Ghbdtn").converted, "Привет")
        self.assertEqual(self.convert("GHBDTN").converted, "ПРИВЕТ")
        self.assertEqual(self.convert("Руддщ").converted, "Hello")

    def test_force_converts_even_ambiguous_text(self):
        decision = self.convert("привет", force=True)
        self.assertTrue(decision.changed)
        self.assertEqual(decision.converted, "ghbdtn")

    def test_single_letter_words(self):
        self.assertEqual(self.convert("z").converted, "я")
        self.assertFalse(self.convert("я").changed)
        self.assertFalse(self.convert("a").changed)


    def test_short_pronouns_and_punctuation_keys(self):
        cases = {
            "z": "я",
            "vs": "мы",
            "ns": "ты",
            "jy": "он",
            "ds": "вы",
            "b[": "их",
            "nt,z": "тебя",
            "'nj": "это",
            "yb[": "них",
            "dc`": "всё",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                decision = self.detector.convert_text(
                    original, threshold=5.0, source_lang="en"
                )
                self.assertTrue(decision.changed)
                self.assertEqual(decision.converted, expected)
                live = self.detector.live_convert(original, "en", 4, 6.0)
                self.assertIsNotNone(live)
                self.assertEqual(live.converted, expected)
        for correct in ("я", "мы", "это", "всё"):
            self.assertFalse(
                self.detector.convert_text(
                    correct, threshold=5.0, source_lang="ru"
                ).changed
            )

    def test_live_handles_russian_letters_on_punctuation_keys(self):
        live = self.detector.live_convert("vj;yj", "en", 4, 6.0)
        self.assertIsNotNone(live)
        self.assertEqual(live.converted, "можно")

    def test_short_common_words(self):
        cases = {
            "пщ": "go",
            "тщ": "no",
            "нуы": "yes",
            "щл": "ok",
            "lf": "да",
            "ye": "ну",
            "yt": "не",
            "yf": "на",
            "djn": "вот",
            "rfr": "как",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                decision = self.detector.convert_text(
                    original, threshold=5.0, source_lang=mapping.script_of(original)
                )
                self.assertTrue(decision.changed)
                self.assertEqual(decision.converted, expected)
                live = self.detector.live_convert(
                    original, mapping.script_of(original), 4, 6.0
                )
                self.assertIsNotNone(live)
                self.assertEqual(live.converted, expected)
        for correct in ("go", "no", "да", "ну", "не", "вот", "как", "yes"):
            self.assertFalse(
                self.detector.convert_text(
                    correct,
                    threshold=5.0,
                    source_lang=mapping.script_of(correct),
                ).changed
            )

    def test_foreign_words_not_in_dictionary(self):
        # "dota" typed with the Russian layout is "вщеф".  It is not in the
        # dictionary, but must still be converted as a plausible foreign word.
        decision = self.detector.convert_text(
            "вщеф", threshold=5.0, source_lang="ru"
        )
        self.assertTrue(decision.changed)
        self.assertEqual(decision.converted, "dota")
        live = self.detector.live_convert("вщеф", "ru", 4, 6.0)
        self.assertIsNotNone(live)
        self.assertEqual(live.converted, "dota")
        self.assertFalse(
            self.detector.convert_text(
                "dota", threshold=5.0, source_lang="en"
            ).changed
        )
        self.assertIsNone(self.detector.live_convert("вще", "ru", 4, 6.0))

    def test_prefixes(self):
        self.assertTrue(self.detector.is_prefix("прив", "ru"))
        self.assertTrue(self.detector.is_prefix("ghbdtn", "en") is False)
        self.assertFalse(self.detector.is_prefix("ghbd", "en"))

    def test_live_convert(self):
        decision = self.detector.live_convert("ghbd", "en", 4, 6.0)
        self.assertIsNotNone(decision)
        self.assertTrue(decision.convert)
        self.assertEqual(decision.converted, "прив")

        full = self.detector.live_convert("ghbdtn", "en", 4, 6.0)
        self.assertIsNotNone(full)
        self.assertEqual(full.converted, "привет")

        # Already a valid Russian prefix / word: do not touch it.
        self.assertIsNone(self.detector.live_convert("прив", "ru", 4, 6.0))
        self.assertIsNone(self.detector.live_convert("привет", "ru", 4, 6.0))
        self.assertIsNone(self.detector.live_convert("hello", "en", 4, 6.0))
        # Too short for live mode.
        self.assertIsNone(self.detector.live_convert("ghb", "en", 4, 6.0))

    def test_user_words_disable_live_and_smart(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": tmp}
        ):
            detector = Detector(auto_detect=False, load_user_words=True)
            detector.add_user_word("ghbdtn", "en")
            self.assertEqual(read_user_words("en"), ["ghbdtn"])
            self.assertTrue(detector.is_user_word("ghbdtn", "en"))
            # "ghbd" is now a prefix of an excluded word -> live waits.
            self.assertIsNone(detector.live_convert("ghbd", "en", 4, 6.0))
            self.assertFalse(detector.convert_text("ghbdtn").changed)
            # Force still wins over the exception.
            self.assertTrue(detector.convert_text("ghbdtn", force=True).changed)

            detector.remove_user_word("ghbdtn", "en")
            self.assertEqual(read_user_words("en"), [])
            self.assertIsNotNone(detector.live_convert("ghbd", "en", 4, 6.0))

    def test_round_trip_of_frequent_words(self):
        # Sanity check: a correctly typed word must not be converted, while its
        # wrong-layout image must be converted back.
        words = ["привет", "спасибо", "пожалуйста", "сегодня", "человек",
                 "hello", "world", "keyboard", "please", "computer"]
        for word in words:
            with self.subTest(word=word):
                source = mapping.script_of(word)
                wrong = mapping.translate_text(word, mapping.other_script(source))
                decision = self.detector.decide_word(wrong, threshold=1.5)
                self.assertIsNotNone(decision)
                self.assertTrue(decision.convert, f"{wrong} -> {decision.converted}")
                self.assertEqual(decision.converted.lower(), word.lower())


if __name__ == "__main__":
    unittest.main()
