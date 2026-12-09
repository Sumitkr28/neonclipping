import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

import autopost

NOW = datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc)
LATER = "2026-11-23T23:00:00Z"


class Covers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = self.home = Path(self.tmp.name)
        (self.data / "c1.mp4").write_bytes(b"x")
        self.calls, self.made = [], []
        self.yt = types.SimpleNamespace(set_thumbnail=lambda home, v, img: self.calls.append(("yt", v, img.name)))
        self.fb = types.SimpleNamespace(set_thumbnail=lambda home, v, img: self.calls.append(("fb", v, img.name)),
                                        public_image_url=lambda home, img: "https://cdn.example/cover.jpg")
        self.state = {"skipped": {}, "posts": {"c1": {
            "title": "Boat chase in GTA 6 😂", "youtube": {"video_id": "Y1", "publish_at": LATER},
            "facebook": {"video_id": "F1", "phase": "scheduled", "publish_at": LATER}}}}
        self.config = {"covers": True}

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, video, text, out):
        self.made.append(text)
        out.write_bytes(b"jpeg")
        return out

    def run_covers(self, **kw):
        autopost._run_covers(self.state, self.config, NOW, kw.get("yt", self.yt), self.fb, self.home, self.data,
                             lambda m: None, make=self.make)

    def test_sets_youtube_and_facebook_once_with_one_cover(self):
        self.run_covers()
        self.run_covers()
        self.assertEqual(self.calls, [("yt", "Y1", "c1-cover.jpg"), ("fb", "F1", "c1-cover.jpg")])
        self.assertEqual(self.made, ["Boat chase in GTA 6 😂"])

    def test_off_public_or_skipped_posts_are_left_alone(self):
        self.config["covers"] = False
        self.run_covers()
        self.config["covers"] = True
        self.state["posts"]["c1"]["youtube"]["publish_at"] = "2026-11-22T00:00:00Z"  # already public
        self.state["skipped"]["c1"] = "x"
        self.run_covers()
        self.assertEqual(self.calls, [])

    def test_a_failing_platform_gives_up_after_three_tries_and_never_raises(self):
        def boom(home, v, img):
            raise RuntimeError("thumbnails not allowed")
        for _ in range(5):
            self.run_covers(yt=types.SimpleNamespace(set_thumbnail=boom))
        self.assertEqual(self.state["attempts"]["c1"]["youtube_cover"], 3)
        self.assertNotIn("cover", self.state["posts"]["c1"]["youtube"])
        self.assertEqual(self.calls, [("fb", "F1", "c1-cover.jpg")])  # Facebook still got its cover

    def test_instagram_cover_link_or_empty(self):
        post = {"title": "t"}
        self.assertEqual(autopost._instagram_cover("c1", post, self.config, self.fb, self.home, self.data,
                                                   lambda m: None, make=self.make), "https://cdn.example/cover.jpg")
        bad = {"title": "t"}

        def fail(video, text, out):
            raise RuntimeError("no frame")
        (self.data / "c1-cover.jpg").unlink()
        self.assertEqual(autopost._instagram_cover("c1", bad, self.config, self.fb, self.home, self.data,
                                                   lambda m: None, make=fail), "")
        self.assertIn("cover_error", bad)  # not retried every run
        self.assertEqual(autopost._instagram_cover("c1", post, {"covers": False}, self.fb, self.home, self.data,
                                                   lambda m: None, make=self.make), "")


    def test_cover_uses_geminis_short_label_when_there_is_one(self):
        self.state["titles"] = {"c1": {"title": "Boat chase in GTA 6", "thumb": "BOAT CHASE"}}
        self.run_covers()
        self.assertEqual(self.made, ["BOAT CHASE"])


class CoverLabel(unittest.TestCase):
    def test_label_is_1_to_3_clean_words_or_empty(self):
        self.assertEqual(autopost.cover_label("Boat chase"), "BOAT CHASE")
        self.assertEqual(autopost.cover_label("MACHINE GUNS?!"), "MACHINE GUNS?!")
        self.assertEqual(autopost.cover_label("😱 too real"), "TOO REAL")
        self.assertEqual(autopost.cover_label("a very long label here"), "")
        self.assertEqual(autopost.cover_label(None), "")



class StudioOnly(Covers):
    """User's choice: the thumbnail picked in YouTube Studio is the cover; Facebook/Instagram follow it."""

    def test_youtube_thumbnail_is_copied_and_followed_never_overwritten(self):
        from unittest import mock
        import io
        self.config["covers"] = "studio"
        urls = {"Y1": "https://i.ytimg.com/vi/Y1/sardefault.jpg?sqp=A"}
        self.yt.thumbnail_urls = lambda home, ids: {v: urls[v] for v in ids if v in urls}
        fetched = []

        def fake_open(req, timeout=0):
            fetched.append(req.full_url)
            return io.BytesIO(("img " + req.full_url).encode())
        with mock.patch.object(autopost.urllib.request, "urlopen", fake_open):
            self.run_covers()
            self.run_covers()  # same thumbnail: nothing new
            urls["Y1"] = "https://i.ytimg.com/vi/Y1/sardefault.jpg?sqp=B"  # the user picked a Studio suggestion
            self.run_covers()
        self.assertEqual(fetched, [urls["Y1"].replace("=B", "=A"), urls["Y1"]])
        self.assertEqual(self.made, [])  # autopost never makes its own cover in studio mode
        self.assertEqual(self.calls, [("fb", "F1", "c1-cover.jpg"), ("fb", "F1", "c1-cover.jpg")])  # no ("yt", ...)
        self.assertTrue((self.data / "c1-cover.jpg").read_bytes().endswith(b"=B"))

    def test_a_finished_clip_never_gets_its_cover_back(self):
        # user (9 Dec): the cleaner deleted the cover, the next run copied it back: "Freed 0 MB" every few minutes
        from unittest import mock
        self.config["covers"] = "studio"
        del self.state["posts"]["c1"]["facebook"]
        self.state["posts"]["c1"]["instagram"] = {"media_id": "M1", "posted_at": "2026-11-23T01:00:00Z"}
        self.yt.thumbnail_urls = lambda home, ids: {v: f"https://i.ytimg.com/vi/{v}/sardefault.jpg?sqp=new" for v in ids}
        with mock.patch.object(autopost.urllib.request, "urlopen") as fetch:
            self.run_covers()
        self.assertFalse([c for c in fetch.call_args_list if "ytimg" in str(c)])
        self.assertFalse((self.data / "c1-cover.jpg").exists())


if __name__ == "__main__":
    unittest.main()


class StudioStep(unittest.TestCase):
    def test_one_short_per_run_gets_designs_badge_and_game_title_never_twice(self):
        import types
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        from PIL import Image
        calls = []

        def designs(vid, folder):
            folder.mkdir(parents=True, exist_ok=True)
            out = []
            for n in (1, 2):
                f = folder / f"{vid}_{n}.png"; Image.new("RGB", (768, 1365), (n * 60, 0, 0)).save(f); out.append(f)
            calls.append(("designs", vid)); return out
        studio = types.SimpleNamespace(gemini_designs=designs, set_game_title=lambda vid: calls.append(("game", vid)) or "set",
                                        close_chrome=lambda: calls.append(("close",)))
        gem = types.SimpleNamespace(choose_image=lambda home, t, imgs, m: 1)
        yt = types.SimpleNamespace(set_thumbnail=lambda home, vid, img: calls.append(("thumb", vid, img.name)))
        state = {"skipped": {}, "titles": {}, "posts": {
            "a": {"title": "Boat chase in GTA 6", "youtube": {"video_id": "VA", "publish_at": LATER}},
            "b": {"title": "Bank job", "youtube": {"video_id": "VB", "publish_at": LATER}}}}
        for _ in range(3):
            autopost._studio_step(state, {"gemini_models": ["m"]}, NOW, yt, d, d, lambda m: None, studio=studio, gem=gem)
        calls[:] = [c for c in calls if c != ("close",)] if calls.count(("close",)) == 2 else calls + [("bad",)]
        self.assertEqual(calls, [("designs", "VA"), ("thumb", "VA", "a-cover.jpg"), ("game", "VA"),
                                 ("designs", "VB"), ("thumb", "VB", "b-cover.jpg"), ("game", "VB")])
        self.assertTrue(state["posts"]["a"]["youtube"]["studio"])


class StudioThumbRedoesTheReel(unittest.TestCase):
    def test_a_reel_prepared_with_the_old_cover_is_prepared_again(self):
        import types
        from datetime import timedelta
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        from PIL import Image

        def designs(vid, folder):
            folder.mkdir(parents=True, exist_ok=True)
            f = folder / f"{vid}_1.png"; Image.new("RGB", (768, 1365)).save(f); return [f]
        studio = types.SimpleNamespace(gemini_designs=designs, set_game_title=lambda vid: "set", close_chrome=lambda: None)
        yt = types.SimpleNamespace(set_thumbnail=lambda home, vid, img: None)
        soon, later = autopost._iso(NOW + timedelta(minutes=40)), autopost._iso(NOW + timedelta(hours=5))
        state = {"skipped": {}, "titles": {}, "posts": {"a": {"title": "t", "youtube": {"video_id": "VA", "publish_at": LATER}}},
                 "ig_prepared": {later: {"clip": "a", "container_id": "C1"}, soon: {"clip": "x", "container_id": "C2"}}}
        autopost._studio_step(state, {"gemini_models": ["m"]}, NOW, yt, d, d, lambda m: None, studio=studio, gem=None)
        self.assertEqual(list(state["ig_prepared"]), [soon])  # the Reel 5 h away is redone; others untouched


class GeminiAppThumbnails(unittest.TestCase):
    """User (25 Nov): every thumbnail drawn by the Gemini app, 9:16, realistic, the clip's title as big text."""

    def test_prompt_uses_the_title_and_keeps_it_adult_realistic_and_not_explicit(self):
        p = autopost.app_thumb_prompt("Can Chad do a backflip in GTA 6? 🔥 #gta6 #viral", "abc")
        self.assertIn("'CAN CHAD DO A BACKFLIP?'", p)
        for must in ("9:16", "photorealistic", "adult", "not explicit", "not a cartoon"):
            self.assertIn(must, p)
        self.assertNotEqual(autopost.app_thumb_prompt("x", "a1"), autopost.app_thumb_prompt("x", "b2"))  # scenes vary

    def test_app_mode_draws_with_the_gemini_app_and_sets_it(self):
        import types
        from PIL import Image
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        calls = []

        def draw(prompt, out):
            out.parent.mkdir(parents=True, exist_ok=True); Image.new("RGB", (768, 1376)).save(out)
            calls.append(("draw", "BIG JUMP" in prompt)); return out
        app = types.SimpleNamespace(gemini_image=draw)
        studio = types.SimpleNamespace(gemini_designs=lambda *a: calls.append(("studio",)), close_chrome=lambda: None,
                                       set_game_title=lambda vid: "set")
        yt = types.SimpleNamespace(set_thumbnail=lambda home, vid, img: calls.append(("thumb", vid, img.name)))
        state = {"skipped": {}, "titles": {}, "posts": {"a": {"title": "Big jump in GTA 6", "youtube": {"video_id": "VA", "publish_at": LATER}}}}
        autopost._studio_step(state, {"gemini_models": ["m"], "covers": "gemini_app"}, NOW, yt, d, d, lambda m: None,
                              studio=studio, gem=None, app=app)
        self.assertEqual(calls, [("draw", True), ("thumb", "VA", "a-cover.jpg")])
        self.assertTrue(state["posts"]["a"]["youtube"]["studio"])

    def test_instagram_only_clip_gets_its_own_app_cover(self):
        """User (30 Nov): YouTube 1 a day, Instagram 2: the extra Reel is a waiting clip, with a Gemini-app cover."""
        import sys
        from unittest import mock
        from PIL import Image
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        clips = [autopost.Clip(cid, "J", f"Clip {cid}", "hook", 50, 0, 40, True) for cid in ("best", "other")]
        for c in clips:
            (d / f"{c.id}.mp4").write_bytes(b"x")
        drawn, prepared = [], []

        def draw(prompt, out):
            out.parent.mkdir(parents=True, exist_ok=True); Image.new("RGB", (768, 1376)).save(out); drawn.append(out.name)
            return out
        ig = types.SimpleNamespace(prepare_reel=lambda home, path, caption, cover_url=None:
                                   prepared.append((path.name, cover_url)) or "C1")
        fb = types.SimpleNamespace(public_image_url=lambda home, img: f"https://img/{img.name}")
        state = {"jobs": {"J": {}}, "posts": {}, "skipped": {}, "titles": {}}
        config = {**autopost.DEFAULT_CONFIG, "covers": "gemini_app", "instagram_per_day": 1}
        with mock.patch.dict(sys.modules, {"autopost_studio": types.SimpleNamespace(close_chrome=lambda: None)}):
            autopost._run_instagram_prepare(state, config, clips, NOW, ig, d, d, lambda m: None, fb=fb,
                                            app=types.SimpleNamespace(gemini_image=draw))
        self.assertEqual(prepared[0], ("other.mp4", "https://img/other-cover.jpg"))  # YouTube keeps the best
        self.assertEqual(drawn[0], "other_app.png")

    def test_app_mode_runs_on_its_own_and_never_composes_a_cover(self):
        from unittest import mock
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); d = Path(tmp.name)
        (d / "a.mp4").write_bytes(b"x")
        made = []
        state = {"skipped": {}, "titles": {}, "posts": {"a": {"title": "t", "youtube": {"video_id": "VA", "publish_at": LATER}}}}
        config = {"covers": "gemini_app", "facebook_enabled": False}
        with mock.patch.object(autopost, "_studio_step") as step, mock.patch.object(autopost, "_sync_youtube_thumbnails"):
            autopost._run_covers(state, config, NOW, None, None, d, d, lambda m: None, make=lambda *a: made.append(a))
        step.assert_called_once()  # the Gemini app thumbnail step runs every run, not only by hand
        self.assertEqual(autopost._instagram_cover("a", state["posts"]["a"], config, None, d, d, lambda m: None,
                                                   make=lambda *a: made.append(a)), "")
        self.assertEqual(made, [])  # the user rejected self-made covers: only the Gemini app image is ever used
