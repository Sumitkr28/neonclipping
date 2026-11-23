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
        moments, english, _ = self.pick("en", gem())
        # YouTube's own English words, only those inside the moments (no translation)
        self.assertTrue(english and all(w["text"].startswith("w") for w in english))
        self.assertTrue(all(any(m["start"] <= w["start"] < m["end"] for m in moments) for w in english))
        self.assertEqual([(m["title"], m["start"], m["score"]) for m in moments], [("Best", 100.0, 90), ("Second", 10.0, 87)])

    def test_hindi_video_gets_translated_words_inside_the_moments(self):
        g = gem()
        moments, english, _ = self.pick("hi", g)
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
        moments, english, _ = autopost.pick_moments("u", "T", cfg, words_of=words_of("hi", speech), gem=gem(raw=raw))
        self.assertEqual([(m["title"], m["score"]) for m in moments], [("Best", 90), ("Second", 87)])

    def test_only_count_moments_and_words_inside_the_video(self):
        raw = RAW + [{"start": "00:02:30", "end": "00:03:19", "title": "Third", "hook": "h"}]
        moments, english, _ = self.pick("hi", gem(raw=raw))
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
        neon = self.add(([{"start": 0, "end": 40}], w, "hi"))
        self.assertEqual(neon.imported, ("src1", w))
        self.assertEqual((neon.body["id"], neon.body["moments"], "url" in neon.body), ("src1", [{"start": 0, "end": 40}], False))
        self.assertEqual(neon.body["language"], "en")

    def test_english_moments_also_use_the_downloaded_source(self):
        neon = self.add(([{"start": 0, "end": 40}], [], "en"))  # no words to import: nothing imported
        self.assertIsNone(neon.imported)
        self.assertEqual((neon.body["id"], "url" in neon.body, neon.body["moments"]), ("src1", False, [{"start": 0, "end": 40}]))

    def test_no_pick_is_the_old_behaviour(self):
        neon = self.add(None)
        self.assertNotIn("moments", neon.body)


if __name__ == "__main__":
    unittest.main()


class IndiaSlot(unittest.TestCase):
    """User's choice: US slots for everything, plus one 7 PM India slot kept for Hindi videos."""
    from datetime import datetime as _dt, timezone as _tz
    NOW = _dt(2026, 11, 23, 4, 0, tzinfo=_tz.utc)  # 09:30 India

    def plan(self, clips, lang_slots):
        state = {"posts": {}, "youtube_slots": {}, "skipped": {}}
        config = {"youtube_slots_et": ["12:00", "18:00", "21:00"], "youtube_window_hours": 24,
                  "uploads_per_24h": 6, "youtube_lang_slots_ist": lang_slots}
        return [(autopost._iso(s), c.id) for s, c in autopost.plan_youtube(state, config, clips, self.NOW)]

    def clip(self, cid, viral, lang=""):
        return autopost.Clip(cid, "j", "t", "h", viral, 0, 1, True, lang=lang)

    def test_the_india_slot_takes_the_best_hindi_clip_and_us_slots_the_rest(self):
        clips = [self.clip("en1", 90), self.clip("hi1", 80, "hi"), self.clip("en2", 70)]
        got = self.plan(clips, {"19:00": ["hi"]})
        self.assertIn(("2026-11-23T13:30:00Z", "hi1"), got)  # 19:00 India = 13:30 UTC
        self.assertEqual([c for s, c in got if s != "2026-11-23T13:30:00Z"], ["en1", "en2"])

    def test_no_hindi_clip_leaves_the_india_slot_empty(self):
        got = self.plan([self.clip("en1", 90), self.clip("en2", 70)], {"19:00": ["hi"]})
        self.assertNotIn("2026-11-23T13:30:00Z", [s for s, _ in got])
        self.assertEqual([c for _, c in got], ["en1", "en2"])

    def test_without_the_setting_nothing_changes(self):
        got = self.plan([self.clip("hi1", 80, "hi"), self.clip("en1", 70)], {})
        self.assertEqual([c for _, c in got], ["hi1", "en1"])


class AddRecordsLanguage(AddWithMoments):
    def test_the_spoken_language_is_stored_on_the_job(self):
        state = {"jobs": {}}
        job = autopost.add_video("https://youtu.be/x", state, self.config, ImportNeon(), info,
                                 pick=lambda u, t, c: ([{"start": 0, "end": 40}], [{"start": 1, "end": 2, "text": "hi"}], "hi"))
        self.assertEqual(state["jobs"][job]["lang"], "hi")


class CreditOnScreen(unittest.TestCase):
    def test_credit_names_the_creator_when_on(self):
        for on, want in ((True, "Clip: Chan"), (False, None)):
            neon = ImportNeon()
            cfg = {**autopost.DEFAULT_CONFIG, "credit_on_screen": on}
            autopost.add_video("https://youtu.be/x", {"jobs": {}}, cfg, neon, info,
                               pick=lambda u, t, c: ([{"start": 0, "end": 30}], [], "en"))
            self.assertEqual(neon.body.get("credit"), want)


class DailyCap(IndiaSlot):
    def test_max_3_a_day_the_hindi_slot_takes_a_place(self):
        state = {"posts": {}, "youtube_slots": {}, "skipped": {}}
        config = {"youtube_slots_et": ["12:00", "18:00", "21:00"], "youtube_window_hours": 48, "uploads_per_24h": 9,
                  "youtube_lang_slots_ist": {"19:00": ["hi"]}, "youtube_max_per_day": 3}
        clips = [self.clip(f"e{n}", 90 - n) for n in range(6)] + [self.clip("h1", 50, "hi")]
        got = autopost.plan_youtube(state, config, clips, self.NOW)
        per = {}
        for s, c in got:
            d = s.astimezone(autopost.IST).date()
            per.setdefault(d, []).append(c.id)
        self.assertTrue(all(len(v) <= 3 for v in per.values()), per)
        self.assertIn("h1", [c.id for _, c in got])  # the Hindi clip kept its 7 PM place


class DropFirst(IndiaSlot):
    def test_on_a_hindi_day_the_730_am_india_slot_is_left_empty(self):
        state = {"posts": {}, "youtube_slots": {}, "skipped": {}}
        config = {"youtube_slots_et": ["12:00", "18:00", "21:00"], "youtube_window_hours": 48, "uploads_per_24h": 99,
                  "youtube_lang_slots_ist": {"19:00": ["hi"]}, "youtube_max_per_day": 3, "youtube_drop_first_et": ["21:00"]}
        clips = [self.clip(f"e{n}", 90 - n) for n in range(6)] + [self.clip("h1", 40, "hi"), self.clip("h2", 30, "hi")]
        got = {autopost._iso(s): c.id for s, c in autopost.plan_youtube(state, config, clips, self.NOW)}
        # 24 Nov (India): 04:30, 07:30, 19:00 (Hindi), 22:30 -> 3 kept, 07:30 empty
        day = {k: v for k, v in got.items() if k in ("2026-11-23T23:00:00Z", "2026-11-24T02:00:00Z",
                                                     "2026-11-24T13:30:00Z", "2026-11-24T17:00:00Z")}
        self.assertEqual(len(day), 3)
        self.assertNotIn("2026-11-24T02:00:00Z", day)  # 07:30 IST left empty
        self.assertIn(day["2026-11-24T13:30:00Z"], ("h1", "h2"))  # the Hindi slot
