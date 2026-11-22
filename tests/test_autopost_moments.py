import types
import unittest

import autopost
import autopost_gemini
from tests.test_autopost_run import FakeNeon, info

WORDS = [{"start": i * 0.5, "end": i * 0.5 + 0.4, "text": f"w{i}"} for i in range(400)]  # 0..200 s
CONFIG = {"make": {"count": 2, "min_len": 30, "max_len": 60}, "gemini_models": ["m"]}
RAW = [{"start": "00:01:40", "end": "00:02:20", "title": "Best", "hook": "h1"},   # Gemini's best pick comes later in the video
       {"start": "00:00:10", "end": "00:00:50", "title": "Second", "hook": "h2"}]


def gem(raw=RAW, translate=None, fail=False):
    def pick(home, title, transcript, count, mn, mx, models, spoken=""):
        if fail:
            raise autopost_gemini.GeminiError("down", transient=True)
        assert "[00:00:00] w0" in transcript
        return [dict(r) for r in raw]

    def tr(home, lines, models, spoken=""):
        tr.lines = lines
        return translate(lines) if translate else {i: f"english {i}" for i, _ in lines}
    return types.SimpleNamespace(pick_moments=pick, translate=tr)


def words_of(lang, words=WORDS):
    return lambda url: (words, lang, 200.0)


class PickMoments(unittest.TestCase):
    def pick(self, lang, g):
        return autopost.pick_moments("u", "T", CONFIG, words_of=words_of(lang), gem=g)

    def test_english_video_keeps_geminis_order_and_youtube_captions(self):
        moments, english = self.pick("en", gem())
        self.assertIsNone(english)
        self.assertEqual([(m["title"], m["start"], m["score"]) for m in moments], [("Best", 100.0, 90), ("Second", 10.0, 87)])

    def test_hindi_video_gets_translated_words_inside_the_moments(self):
        g = gem()
        moments, english = self.pick("hi", g)
        self.assertTrue(english)
        self.assertTrue(all(any(m["start"] <= w["start"] < w["end"] <= m["end"] for m in moments) for w in english))
        self.assertEqual({w["text"] for w in english}, {"english"} | {i for i, _ in g.translate.lines})
        self.assertTrue(all(len(text.split()) <= 7 for _, text in g.translate.lines))  # short caption phrases

    def test_gemini_down(self):
        self.assertIsNone(self.pick("en", gem(fail=True)))  # English: NeonClipping's own finder
        with self.assertRaises(RuntimeError):
            self.pick("hi", gem(fail=True))  # never post captions in the original language

    def test_too_few_translations_fail(self):
        with self.assertRaises(RuntimeError):
            self.pick("hi", gem(translate=lambda lines: {lines[0][0]: "only one"}))

    def test_a_silent_moment_is_dropped_and_ranks_close_up(self):
        raw = [RAW[0], {"start": "00:02:40", "end": "00:03:15", "title": "Silent", "hook": "h"}, RAW[1]]
        cfg = {**CONFIG, "make": {**CONFIG["make"], "count": 3}}
        speech = [w for w in WORDS if w["start"] < 150]  # nobody speaks after 150 s
        moments, english = autopost.pick_moments("u", "T", cfg, words_of=words_of("hi", speech), gem=gem(raw=raw))
        self.assertEqual([(m["title"], m["score"]) for m in moments], [("Best", 90), ("Second", 87)])

    def test_only_count_moments_and_words_inside_the_video(self):
        raw = RAW + [{"start": "00:02:30", "end": "00:03:19", "title": "Third", "hook": "h"}]
        moments, english = self.pick("hi", gem(raw=raw))
        self.assertEqual(len(moments), 2)  # count is 2
        self.assertTrue(all(w["end"] <= 199 for w in english))

    def test_no_captions_uses_the_local_finder(self):
        self.assertIsNone(autopost.pick_moments("u", "T", CONFIG, words_of=words_of("hi", []), gem=gem()))

    def test_spread_times_each_word_inside_its_phrase(self):
        ws = autopost.spread(10.0, 11.0, "one two three four")
        self.assertEqual([w["text"] for w in ws], ["one", "two", "three", "four"])
        self.assertEqual((ws[0]["start"], ws[-1]["end"]), (10.0, 11.0))
        self.assertTrue(all(w["start"] < w["end"] for w in ws))


class ImportNeon(FakeNeon):
    def __init__(self):
        super().__init__(False)
        self.imported = None

    def import_words(self, sid, words):
        self.imported = (sid, words)


class AddWithMoments(unittest.TestCase):
    config = {**autopost.DEFAULT_CONFIG}

    def add(self, picked):
        neon = ImportNeon()
        autopost.add_video("https://youtu.be/x", {"jobs": {}}, self.config, neon, info, pick=lambda u, t, c: picked)
        return neon

    def test_translated_captions_are_imported_and_make_uses_the_source(self):
        w = [{"start": 1, "end": 2, "text": "hi"}]
        neon = self.add(([{"start": 0, "end": 40}], w))
        self.assertEqual(neon.imported, ("src1", w))
        self.assertEqual((neon.body["id"], neon.body["moments"], "url" in neon.body), ("src1", [{"start": 0, "end": 40}], False))
        self.assertEqual(neon.body["language"], "en")

    def test_english_moments_keep_the_url(self):
        neon = self.add(([{"start": 0, "end": 40}], None))
        self.assertIsNone(neon.imported)
        self.assertEqual((neon.body["url"], neon.body["moments"]), ("https://youtu.be/x", [{"start": 0, "end": 40}]))

    def test_no_pick_is_the_old_behaviour(self):
        neon = self.add(None)
        self.assertNotIn("moments", neon.body)


if __name__ == "__main__":
    unittest.main()
