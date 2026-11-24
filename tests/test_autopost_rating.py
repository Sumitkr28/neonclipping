import json
import tempfile
import types
import unittest
from pathlib import Path

import autopost
import autopost_gemini
from tests.test_autopost_moments import RAW, WORDS, words_of

CONFIG = {"make": {"count": 2, "min_len": 30, "max_len": 60}, "gemini_models": ["m"]}


class WatchFirst(unittest.TestCase):
    """User (24 Nov): clips were boring because Gemini only read the words; now it watches the video."""

    def gem(self, watch):
        calls = {}

        def pick(home, title, transcript, count, mn, mx, models, spoken=""):
            calls["words"] = count
            return [dict(r) for r in RAW]

        def watch_moments(home, url, title, duration, count, mn, mx, models, spoken=""):
            calls["watch"] = (url, count)
            return watch()
        return types.SimpleNamespace(pick_moments=pick, watch_moments=watch_moments, translate=None), calls

    def test_gemini_watches_the_video_and_asks_for_reserves_when_rating(self):
        g, calls = self.gem(lambda: [{"start": "00:01:00", "end": "00:01:30", "title": "Crash", "hook": "h", "score": 9}])
        cfg = {**CONFIG, "rate_clips": True}
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", cfg, words_of=words_of("en"), gem=g)
        self.assertEqual(calls["watch"], ("https://www.youtube.com/watch?v=6y23cQpanKA", 2 + autopost.RESERVE_MOMENTS))
        self.assertNotIn("words", calls)
        self.assertEqual([m["title"] for m in moments], ["Crash"])

    def test_falls_back_to_the_words_when_gemini_cannot_watch(self):
        def down():
            raise autopost_gemini.GeminiError("busy", transient=True)
        g, calls = self.gem(down)
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG, words_of=words_of("en"), gem=g)
        self.assertEqual(calls["words"], 2)
        self.assertEqual(len(moments), 2)


class BoringCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        clip = {"hook": "Wait for it", "axes": {"ai": 1}, "viral": 50}
        (self.data / "J.state.json").write_text(json.dumps({"status": "done", "clips": [
            {"file": f, **clip, "title": f"Big jump number {f}", "start": n * 100, "end": n * 100 + 30} for n, f in enumerate("ABCD")]}))
        for f in "ABCD":
            (self.data / f"{f}.mp4").write_bytes(b"x")
        self.state = {"jobs": {"J": {"approved": True, "url": "u"}}, "skipped": {}, "posts": {}, "titles": {}}
        self.config = {"min_score": 0, "topic": "", "rate_clips": True, "min_clip_score": 7, "make": {"count": 2},
                       "gemini_models": ["m"]}

    def tearDown(self):
        self.tmp.cleanup()

    def rate(self, scores):
        gem = types.SimpleNamespace(rate_clip=lambda home, path, title, models: scores[path.stem])
        return autopost.rate_clips(self.state, self.config, self.data, Path("."), gem)

    def test_unwatched_clips_wait(self):
        eligible, skipped = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual((eligible, skipped), ([], {}))

    def test_boring_clips_are_skipped_and_the_best_two_post(self):
        self.rate({"A": {"score": 3, "why": "walking"}, "B": {"score": 8, "why": "crash"},
                   "C": {"score": 9, "why": "chase"}, "D": {"score": 7, "why": "ok"}})
        eligible, skipped = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual([c.id for c in eligible], ["C", "B"])  # D (7) stays a reserve: make.count is 2
        self.assertTrue(skipped["A"].startswith("boring: Gemini rated it 3/10"))

    def test_gemini_down_passes_a_clip_after_the_last_try(self):
        def down(home, path, title, models):
            raise autopost_gemini.GeminiError("busy", transient=True)
        gem = types.SimpleNamespace(rate_clip=down)
        for _ in range(autopost.RATE_TRIES):
            autopost.rate_clips(self.state, self.config, self.data, Path("."), gem)
        self.assertEqual(self.state["ratings"]["A"]["score"], None)
        eligible, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual(len(eligible), 2)


if __name__ == "__main__":
    unittest.main()
