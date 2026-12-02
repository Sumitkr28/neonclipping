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
            calls.setdefault("words", []).append(count)
            return [dict(r) for r in RAW]

        def watch_moments(home, url, title, duration, count, mn, mx, models, spoken="", windows=None):
            calls["watch"] = (url, count)
            calls["windows"] = windows
            return watch()
        return types.SimpleNamespace(pick_moments=pick, watch_moments=watch_moments, translate=None), calls

    def test_gemini_watches_the_video_and_asks_for_reserves_when_rating(self):
        g, calls = self.gem(lambda: [{"start": "00:01:00", "end": "00:01:30", "title": "Crash", "hook": "h", "score": 9}])
        cfg = {**CONFIG, "rate_clips": True}
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", cfg, words_of=words_of("en"), gem=g)
        self.assertEqual(calls["watch"], ("https://www.youtube.com/watch?v=6y23cQpanKA", 2 + autopost.SPARE_MOMENTS))
        self.assertNotIn("words", calls)
        self.assertEqual([m["title"] for m in moments], ["Crash"])

    def test_falls_back_to_the_words_when_gemini_cannot_watch(self):
        def down():
            raise autopost_gemini.GeminiError("busy", transient=True)
        g, calls = self.gem(down)
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG, words_of=words_of("en"), gem=g)
        self.assertEqual(calls["words"], [2])
        self.assertEqual(len(moments), 2)

    def test_a_video_without_captions_is_still_watched(self):
        """26 Nov: a caption-less compilation went to NeonClipping's finder (2 of 3 clips boring, no spares)."""
        g, calls = self.gem(lambda: [{"start": "00:01:00", "end": "00:01:30", "title": "Gator", "hook": "h", "score": 9}])
        moments, words, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG,
                                                  words_of=lambda url: ([], "", 510.0), gem=g)
        self.assertEqual(([m["title"] for m in moments], words), (["Gator"], []))

    def test_no_captions_and_gemini_down_uses_the_local_finder_without_asking_about_nothing(self):
        def down():
            raise autopost_gemini.GeminiError("busy", transient=True)
        g, calls = self.gem(down)
        self.assertIsNone(autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG,
                                                words_of=lambda url: ([], "", 510.0), gem=g))
        self.assertNotIn("words", calls)  # an empty transcript is never sent to Gemini

    def test_a_long_video_is_watched_only_at_its_caption_hot_spots(self):
        g, calls = self.gem(lambda: [{"start": "00:01:40", "end": "00:02:20", "title": "Crash", "hook": "h", "score": 9}])
        long_words = [{"start": i * 5.0, "end": i * 5.0 + 0.4, "text": f"w{i}"} for i in range(int(4 * 3600 / 5))]
        autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG,
                              words_of=lambda url: (long_words, "en", 4 * 3600.0), gem=g)
        self.assertEqual(len(calls["words"]), 2)  # 4 hours of captions: 2 text requests of 3 hours at most
        self.assertTrue(calls["windows"])  # then only the spots are watched, with context around each
        self.assertIn((100 - autopost.SPOT_PAD, 140 + autopost.SPOT_PAD), calls["windows"])


class BoringCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        clip = {"hook": "Wait for it", "axes": {"ai": 1}, "viral": 50}
        (self.data / "J.state.json").write_text(json.dumps({"status": "done", "clips": [
            {"file": f, **clip, "title": f"Big jump number {f}", "start": n * 100, "end": n * 100 + 30} for n, f in enumerate("ABCD")]}))
        for f in "ABCD":
            (self.data / f"{f}.mp4").write_bytes(b"x")
        self.state = {"jobs": {"J": {"approved": True, "url": "u"}}, "skipped": {}, "posts": {},
                      "titles": {f: {"title": f"Big jump {f} in GTA 6"} for f in "ABCD"}}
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

    def test_a_title_the_short_does_not_show_fails_the_check(self):
        """User (27 Nov): "alligator" in the title, but the alligator only came at the very end."""
        seen = []

        def judge(home, path, title, models):
            seen.append(title)
            return {"score": 8, "why": "alligator attack", "title_shown": path.stem != "A"}
        autopost.rate_clips(self.state, self.config, self.data, Path("."), types.SimpleNamespace(rate_clip=judge))
        self.assertIn("Big jump A in GTA 6", seen)  # judged with the title viewers will see
        self.assertEqual(self.state["ratings"]["A"]["score"], 4)
        _, skipped = autopost.candidates(self.state, self.config, self.data)
        self.assertIn("title", skipped["A"])

    def test_a_clip_waits_for_its_title_before_the_check(self):
        del self.state["titles"]["B"]
        self.rate({f: {"score": 8, "why": "ok", "title_shown": True} for f in "ABCD"})
        self.assertEqual(sorted(self.state["ratings"]), ["A", "C", "D"])

    def test_all_waiting_clips_are_judged_at_the_same_time(self):
        """User (26 Nov): "do work fast": was one clip (~4 min) per 5-minute run."""
        import threading
        together = threading.Barrier(4, timeout=5)  # breaks unless all 4 clips are being judged at once

        def judge(home, path, title, models):
            together.wait()
            return {"score": 8, "why": "ok"}
        autopost.rate_clips(self.state, self.config, self.data, Path("."), types.SimpleNamespace(rate_clip=judge))
        self.assertEqual(sorted(self.state["ratings"]), ["A", "B", "C", "D"])

    def test_gemini_down_passes_a_clip_after_the_last_try(self):
        def down(home, path, title, models):
            raise autopost_gemini.GeminiError("busy", transient=True)
        gem = types.SimpleNamespace(rate_clip=down)
        for _ in range(autopost.RATE_TRIES):
            autopost.rate_clips(self.state, self.config, self.data, Path("."), gem)
        self.assertEqual(self.state["ratings"]["A"]["score"], None)
        eligible, _ = autopost.candidates(self.state, self.config, self.data)
        self.assertEqual(len(eligible), 2)


class Spares(unittest.TestCase):
    """User: make only the clips needed; when one is boring, make the next best moment instead."""

    def test_a_boring_clip_makes_the_next_spare_once_and_it_is_approved_with_its_video(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            (data / "J.state.json").write_text(json.dumps({"status": "done", "clips": [
                {"file": "A", "title": "Big jump A", "hook": "h", "axes": {"ai": 1}, "viral": 50, "start": 0, "end": 40}]}))
            (data / "A.mp4").write_bytes(b"x")
            state = {"jobs": {"J": {"approved": False, "url": "u", "title": "V", "spares": [{"start": 90, "end": 130}],
                                    "make_body": {"id": "S", "layout": "fill"}}}, "skipped": {}, "posts": {},
                     "titles": {"A": {"title": "Big jump A in GTA 6"}}}
            config = {"rate_clips": True, "min_clip_score": 7, "gemini_models": ["m"], "make": {"count": 1}}
            made = []
            neon = types.SimpleNamespace(ensure_running=lambda: None, make=lambda body: made.append(body) or "K")
            gem = types.SimpleNamespace(rate_clip=lambda *a: {"score": 2, "why": "walking"})
            autopost.rate_clips(state, config, data, Path("."), gem, neon=neon)
            autopost.rate_clips(state, config, data, Path("."), gem, neon=neon)  # already rated: nothing new
            self.assertEqual(made, [{"id": "S", "layout": "fill", "moments": [{"start": 90, "end": 130}]}])
            self.assertEqual((state["jobs"]["K"]["parent"], state["jobs"]["J"]["spares"]), ("J", []))
            autopost.approve("J", state, {"review": True}, Path(d))
            self.assertTrue(state["jobs"]["K"]["approved"])


class FetchParts(unittest.TestCase):
    """Only the chosen moments are downloaded and joined; times and captions move onto the joined file."""

    def test_moments_and_words_map_onto_the_joined_file(self):
        import subprocess
        import ytdl
        from unittest import mock

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def download(self, urls):
                r = next(iter(self.opts["download_ranges"]({}, None)))
                out = self.opts["outtmpl"].replace("%(ext)s", "mp4")
                length = r["end_time"] - r["start_time"]
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=d={length}:s=160x120:r=10",
                                "-f", "lavfi", "-i", f"sine=d={length}", "-shortest", "-c:v", "libx264", "-c:a", "aac", out],
                               check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as d, mock.patch.object(ytdl, "YDL", FakeYDL):
            moments = [{"start": 100.0, "end": 110.0, "title": "a"}, {"start": 500.0, "end": 506.0, "title": "b"}]
            words = [{"start": 101.0, "end": 101.5, "text": "hi"}, {"start": 503.0, "end": 503.4, "text": "yo"},
                     {"start": 300.0, "end": 300.4, "text": "outside"}]
            sid, ms, ws = autopost.fetch_parts("u", moments, words, Path(d), 720)
            pad = autopost.PART_PAD
            self.assertAlmostEqual(ms[0]["start"], pad, places=1)
            self.assertAlmostEqual(ms[1]["start"], (10 + 2 * pad) + pad, places=1)  # after the first part
            self.assertEqual([w["text"] for w in ws], ["hi", "yo"])
            self.assertAlmostEqual(ws[1]["start"], ms[1]["start"] + 3, places=1)
            from autopost_cover import _duration
            self.assertAlmostEqual(_duration(Path(d) / f"{sid}.mp4"), (10 + 2 * pad) + (6 + 2 * pad), delta=0.3)


if __name__ == "__main__":
    unittest.main()


class WatchKeepsWhatItSaw(unittest.TestCase):
    def test_the_daily_limit_part_way_keeps_the_moments_already_found(self):
        calls = []

        def http(req):
            calls.append(req)
            if len(calls) > 1:
                return json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "limit"}}).encode()
            text = json.dumps({"moments": [{"start": "00:00:10", "end": "00:00:50", "title": "t", "hook": "h", "score": 8}]})
            return json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]}).encode()
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "gemini_key.txt").write_text("k")
            found = autopost_gemini.watch_moments(Path(d), "https://www.youtube.com/watch?v=x", "T", 3600, 3, 40, 45,
                                                  ["m"], http=http, chunk=1200)
        self.assertEqual([m["score"] for m in found], [8])
        self.assertEqual(len(calls), 2)  # stopped at the first refusal, did not try the third part


class LongVideoNeverDownloadsItAll(unittest.TestCase):
    """User (24 Nov): a 12-hour video started an 11 GB download when Gemini was busy. Never again."""
    LONG = [{"start": i * 5.0, "end": i * 5.0 + 0.4, "text": f"w{i}"} for i in range(int(4 * 3600 / 5))]

    def pick(self, gem):
        return autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG, gem=gem, sleep=lambda s: None,
                                     words_of=lambda url: (self.LONG, "en", 4 * 3600.0))

    def busy(self, *a, **k):
        raise autopost_gemini.GeminiError("503", transient=True)

    def test_gemini_down_is_an_error_not_a_full_download(self):
        with self.assertRaises(RuntimeError) as e:
            self.pick(types.SimpleNamespace(pick_moments=self.busy, watch_moments=self.busy))
        self.assertIn("Gemini is busy", str(e.exception))

    def test_watching_fails_so_the_caption_picks_are_used(self):
        got = self.pick(types.SimpleNamespace(watch_moments=self.busy,
                                              pick_moments=lambda *a, **k: [dict(r) for r in RAW]))
        self.assertTrue(got[0])

    def test_a_busy_moment_is_waited_out(self):
        tries = []

        def flaky(*a, **k):
            tries.append(1)
            if len(tries) < 3:
                raise autopost_gemini.GeminiError("503", transient=True)
            return [dict(r) for r in RAW]
        got = self.pick(types.SimpleNamespace(pick_moments=flaky, watch_moments=self.busy))
        self.assertTrue(got[0])


class TwoKeys(unittest.TestCase):
    def test_a_second_key_is_tried_when_the_first_is_out_of_quota(self):
        used = []

        def http(req):
            used.append(req.get_header("X-goog-api-key"))
            if used[-1] == "k1":
                return json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota"}}).encode()
            return json.dumps({"candidates": [{"content": {"parts": [{"text": '{"best": 2}'}]}}]}).encode()
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "gemini_key.txt").write_text("k1\nk2\n")
            self.assertEqual(autopost_gemini.load_key(Path(d)), "k1")
            got, _ = autopost_gemini._run(Path(d), "p", ["m"], http=http, schema=autopost_gemini.BEST_SCHEMA,
                                          parse=lambda a: a["best"])
        self.assertEqual((got, used), (2, ["k1", "k2"]))


class MinimumLength(unittest.TestCase):
    def test_a_short_moment_is_stretched_to_the_minimum(self):
        g = types.SimpleNamespace(watch_moments=lambda *a, **k: [{"start": "00:01:00", "end": "00:01:20", "title": "t",
                                                                  "hook": "h", "score": 9}], pick_moments=None)
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", CONFIG, words_of=words_of("en"), gem=g)
        self.assertEqual((moments[0]["start"], moments[0]["end"]), (60.0, 60.0 + CONFIG["make"]["min_len"]))


class RoomierCam(unittest.TestCase):
    """User (24 Nov): the face in the bottom panel was zoomed in so far it looked blurry."""

    def test_the_face_box_grows_toward_the_panel_shape_inside_the_frame(self):
        c = autopost.roomier_cam({"x": 0.0466, "y": 0.4171, "w": 0.1161, "h": 0.238}, 16 / 9, (1080 / 1920) / 0.32)
        self.assertAlmostEqual(c["w"], 0.1161 * autopost.CAM_ZOOM_OUT, places=3)  # 1.8x wider: ~2.7x zoom, not ~5x
        self.assertAlmostEqual((c["w"] * 16 / 9) / c["h"], (1080 / 1920) / 0.32, places=2)  # the panel's shape
        self.assertTrue(0 <= c["x"] and c["x"] + c["w"] <= 1 and 0 <= c["y"] and c["y"] + c["h"] <= 1)

    def test_an_incomplete_box_is_left_alone(self):
        self.assertEqual(autopost.roomier_cam({"x": 0}, 16 / 9, 1.76), {"x": 0})


class GeminiAppHotSpots(unittest.TestCase):
    """User (25 Nov): ask Gemini, which already watched the video, for the best parts, instead of reading captions."""
    LONG = [{"start": i * 5.0, "end": i * 5.0 + 0.4, "text": f"w{i}"} for i in range(int(4 * 3600 / 5))]

    def test_the_app_names_the_spots_and_captions_are_not_read(self):
        calls = {}
        app = types.SimpleNamespace(ask_gemini_app=lambda q: "1:43:20-1:44:05 | Cops ambush | They set him up | 8\n"
                                                             "0:10:00-0:10:44 | Bear attack | Bad idea | 9")

        def watch(home, url, title, duration, count, mn, mx, models, spoken="", windows=None):
            calls["windows"] = windows
            return [{"start": "00:10:05", "end": "00:10:45", "title": "Bear", "hook": "h", "score": 9}]
        g = types.SimpleNamespace(watch_moments=watch, pick_moments=lambda *a, **k: calls.setdefault("words", True))
        moments, _, _ = autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", {**CONFIG, "app_moments": True}, gem=g,
                                              app=app, sleep=lambda s: None,
                                              words_of=lambda url: (self.LONG, "en", 4 * 3600.0))
        self.assertNotIn("words", calls)  # no caption hot-spot requests
        self.assertEqual(calls["windows"][0], (600 - autopost.SPOT_PAD, 644 + autopost.SPOT_PAD))
        self.assertEqual(moments[0]["title"], "Bear")


class EnglishOnly(unittest.TestCase):
    """User (3 Dec): the new gaming channel is English only."""

    def test_a_hindi_video_is_refused_with_a_clear_reason(self):
        cfg = {**CONFIG, "english_only": True}
        with self.assertRaises(RuntimeError) as e:
            autopost.pick_moments("https://youtu.be/6y23cQpanKA", "T", cfg, words_of=words_of("hi"), gem=None)
        self.assertIn("English only", str(e.exception))
